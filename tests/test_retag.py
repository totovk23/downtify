"""Tests for the library retag pass.

The retag rewrites tags in files the user already has in a media
server, so the two properties that matter most are covered here: it
writes nothing without an explicit apply, and it touches only
album-level fields (never cover art, lyrics, title or artists).

Offline: MusicBrainz is disabled and mutagen is mocked.
"""

from __future__ import annotations

from unittest.mock import MagicMock, patch

import pytest

from downtify import retag


def _row(path, name, artists, album, album_artist='', **extra):
    row = {
        'path': path,
        'song_id': path,
        'name': name,
        'artists': artists,
        'artist': ', '.join(artists),
        'album_name': album,
        'album_artist': album_artist,
        'release_date': '',
        'track_number': '1',
        'album_track_total': '',
    }
    row.update(extra)
    return row


@pytest.fixture
def library(tmp_path, monkeypatch):
    """A library shaped like the one that split an album in three."""

    rows = [
        _row(
            '/m/a.mp3',
            'Sorry For Party Rocking',
            ['LMFAO'],
            'Sorry For Party Rocking (Deluxe Version)',
            'LMFAO',
        ),
        _row(
            '/m/b.mp3',
            'Take It To The Hole',
            ['LMFAO', 'Busta Rhymes'],
            'Sorry For Party Rocking (Deluxe Version)',
            'Various Artists',
        ),
        _row(
            '/m/c.mp3',
            'Hot Dog',
            ['LMFAO'],
            'Sorry For Party Rocking',
            'LMFAO',
        ),
    ]
    for row in rows:
        (tmp_path / row['path'].split('/')[-1]).touch()
    monkeypatch.setattr(retag, 'scan', lambda root: rows)
    return tmp_path


def test_plan_unifies_a_split_album(library):
    plan = retag.plan(library, use_musicbrainz=False, use_fingerprint=False)
    assert len(plan.albums) == 1
    album = next(iter(plan.albums.values()))
    assert album['albumArtist'] == 'LMFAO'
    assert album['tracks'] == 3


def test_plan_writes_nothing(library):
    """A plan is a dry run: no writer may be reached."""

    with patch.object(retag, 'apply_change') as writer:
        retag.plan(library, use_musicbrainz=False, use_fingerprint=False)
    writer.assert_not_called()


def test_only_files_that_actually_change_are_pending(library):
    plan = retag.plan(library, use_musicbrainz=False, use_fingerprint=False)
    pending = {c.path for c in plan.pending}
    # b.mp3 had the wrong album artist, c.mp3 the wrong album title;
    # a.mp3 already agreed with the resolved identity.
    assert '/m/b.mp3' in pending
    assert '/m/c.mp3' in pending
    assert '/m/a.mp3' not in pending


def test_diff_reports_before_and_after(library):
    plan = retag.plan(library, use_musicbrainz=False, use_fingerprint=False)
    change = next(c for c in plan.pending if c.path == '/m/b.mp3')
    diff = change.diff()
    assert diff['album_artist'] == {
        'antes': 'Various Artists',
        'despues': 'LMFAO',
    }


def test_fingerprint_is_skipped_when_acoustid_is_unavailable(
    library, monkeypatch
):
    monkeypatch.setattr(retag.musicbrainz, 'acoustid_enabled', lambda: False)
    monkeypatch.setattr(
        retag.musicbrainz,
        'lookup_by_fingerprint',
        lambda *a: pytest.fail('AcoustID must not be called'),
    )
    retag.plan(library, use_musicbrainz=False, use_fingerprint=True)


# ── surgical writes ────────────────────────────────────────────────
def _change(**after):
    base = {
        'album_name': 'Sorry for Party Rocking',
        'album_artist': 'LMFAO',
        'release_date': '2011-06-21',
        'album_track_total': 16,
        'mb_album_id': 'rel-1',
        'mb_release_group_id': 'rg-1',
        'mb_album_artist_id': 'art-1',
        'mb_track_id': 'rec-1',
    }
    base.update(after)
    return retag.FileChange(path='/m/x.mp3', before={}, after=base)


def test_mp3_write_never_touches_cover_art_or_lyrics(tmp_path):
    """embed_metadata drops APIC frames; the retag writer must not."""

    path = tmp_path / 'song.mp3'
    path.touch()
    tags = MagicMock()
    tags.get.return_value = None
    audio = MagicMock(tags=tags)
    with patch.object(retag, 'MP3', return_value=audio):
        assert retag.apply_change(
            retag.FileChange(path=str(path), before={}, after=_change().after)
        )

    cleared = [c.args[0] for c in tags.delall.call_args_list]
    assert not any(str(a).startswith('APIC') for a in cleared)
    assert not any(str(a).startswith('USLT') for a in cleared)
    assert not any(str(a).startswith('TIT2') for a in cleared)
    assert not any(str(a).startswith('TPE1') for a in cleared)


def test_mp3_write_sets_the_album_fields(tmp_path):
    path = tmp_path / 'song.mp3'
    path.touch()
    tags = MagicMock()
    tags.get.return_value = None
    audio = MagicMock(tags=tags)
    with patch.object(retag, 'MP3', return_value=audio):
        retag.apply_change(
            retag.FileChange(path=str(path), before={}, after=_change().after)
        )

    written = {
        call.args[0]: call.args[1][0] for call in tags.setall.call_args_list
    }
    assert written['TALB'].text == ['Sorry for Party Rocking']
    assert written['TPE2'].text == ['LMFAO']
    assert str(written['TDRC'].text[0]) == '2011-06-21'

    descs = {
        c.args[0].desc
        for c in tags.add.call_args_list
        if isinstance(c.args[0], retag.TXXX)
    }
    assert 'MusicBrainz Album Id' in descs
    assert 'MusicBrainz Release Group Id' in descs


def test_write_reports_failure_instead_of_raising(tmp_path):
    path = tmp_path / 'song.mp3'
    path.touch()
    with patch.object(retag, 'MP3', side_effect=OSError('boom')):
        assert not retag.apply_change(
            retag.FileChange(path=str(path), before={}, after=_change().after)
        )


def test_missing_file_is_reported_not_crashed():
    assert not retag.apply_change(
        retag.FileChange(
            path='/m/does-not-exist.mp3', before={}, after=_change().after
        )
    )


def test_reading_tags_yields_numeric_track_totals(tmp_path, monkeypatch):
    """Tags are strings; the identity carries ints.

    Without coercion a re-run sees "12" != 12 and rewrites every file in
    the library to change nothing.
    """

    path = tmp_path / 'song.mp3'
    path.touch()
    monkeypatch.setattr(
        retag,
        '_read_id3',
        lambda _audio: {
            'name': 'T',
            'artist': 'A',
            'album_name': 'Alb',
            'album_artist': 'A',
            'track_number': '3',
            'album_track_total': '12',
        },
    )
    monkeypatch.setattr(retag, 'MP3', lambda *a, **k: MagicMock())
    row = retag.read_tags(path)
    assert row['album_track_total'] == 12
    assert row['track_number'] == 3


def test_a_second_retag_finds_nothing_to_change(tmp_path, monkeypatch):
    """The retag must be idempotent."""

    rows = [
        _row(
            '/m/a.mp3',
            'One',
            ['LMFAO'],
            'Party Rock',
            'LMFAO',
            release_date='2009',
            album_track_total=12,
        ),
        _row(
            '/m/b.mp3',
            'Two',
            ['LMFAO'],
            'Party Rock',
            'LMFAO',
            release_date='2009',
            album_track_total=12,
        ),
    ]
    monkeypatch.setattr(retag, 'scan', lambda root: rows)
    plan = retag.plan(tmp_path, use_musicbrainz=False, use_fingerprint=False)
    assert plan.pending == []
