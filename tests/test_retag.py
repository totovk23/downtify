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


# ── lyrics backfill ────────────────────────────────────────────────
def _mk(tmp_path, name, sidecar=False):
    path = tmp_path / name
    path.write_bytes(b'')
    if sidecar:
        path.with_suffix('.lrc').write_text('[00:01.00] x', encoding='utf-8')
    return path


def test_a_tag_that_is_already_synced_is_not_a_candidate(
    tmp_path, monkeypatch
):
    listo = _mk(tmp_path, 'listo.mp3')
    plano = _mk(tmp_path, 'plano.mp3')
    monkeypatch.setattr(
        retag,
        '_embedded_lyrics',
        lambda p: '[00:12.00] linea' if 'listo' in str(p) else 'sin marcas',
    )
    rows = [{'path': str(listo)}, {'path': str(plano)}]
    cands = retag.lyrics_candidates(rows)
    assert [c.path for c in cands] == [str(plano)]


def test_a_sidecar_does_not_excuse_a_plain_tag(tmp_path, monkeypatch):
    """The library's shape after the first pass: a .lrc beside the file
    but plain text inside it.

    A media server reads lyrics from the tag and decides they are synced
    by finding timestamps there, so the sidecar alone changes nothing.
    """

    path = _mk(tmp_path, 'song.mp3', sidecar=True)
    monkeypatch.setattr(retag, '_embedded_lyrics', lambda _p: 'sin marcas')
    cands = retag.lyrics_candidates([{'path': str(path)}])
    assert len(cands) == 1
    assert cands[0].has_sidecar
    assert cands[0].has_embedded


def test_a_dry_run_never_asks_lrclib(tmp_path, monkeypatch):
    path = _mk(tmp_path, 'song.mp3')
    monkeypatch.setattr(retag, '_has_embedded_lyrics', lambda _p: False)
    monkeypatch.setattr(
        retag.lyrics_mod,
        'fetch',
        lambda *a, **k: pytest.fail('a plan must not hit the network'),
    )
    retag.lyrics_candidates([{'path': str(path)}])


def test_an_existing_sidecar_is_used_without_asking_lrclib(
    tmp_path, monkeypatch
):
    """A second pass over a library it already filled costs no requests."""

    path = _mk(tmp_path, 'song.mp3', sidecar=True)
    monkeypatch.setattr(retag, 'time', MagicMock())
    monkeypatch.setattr(
        retag.lyrics_mod,
        'fetch',
        lambda *a, **k: pytest.fail('the sidecar was right there'),
    )
    embedder = MagicMock()
    monkeypatch.setattr(retag, 'embed_lyrics', embedder)

    cand = retag.LyricsCandidate(
        path=str(path), has_embedded=True, has_sidecar=True
    )
    stats = retag.apply_lyrics([cand], {str(path): {'name': 'x'}})

    embedder.assert_called_once()
    assert stats['from_sidecar'] == 1


def test_a_file_with_no_lyrics_gets_them_embedded(tmp_path, monkeypatch):
    path = _mk(tmp_path, 'song.mp3')
    monkeypatch.setattr(retag, 'time', MagicMock())
    monkeypatch.setattr(
        retag.lyrics_mod,
        'fetch',
        lambda *a, **k: retag.lyrics_mod.Lyrics(
            plain='texto', synced='[00:01.00] texto'
        ),
    )
    embedder = MagicMock()
    monkeypatch.setattr(retag, 'embed_lyrics', embedder)

    cand = retag.LyricsCandidate(path=str(path), has_embedded=False)
    retag.apply_lyrics([cand], {str(path): {'name': 'x'}})
    embedder.assert_called_once()


def test_a_track_lrclib_does_not_have_is_counted_not_crashed(
    tmp_path, monkeypatch
):
    path = _mk(tmp_path, 'instrumental.mp3')
    monkeypatch.setattr(retag, 'time', MagicMock())
    monkeypatch.setattr(retag.lyrics_mod, 'fetch', lambda *a, **k: None)
    cand = retag.LyricsCandidate(path=str(path), has_embedded=False)
    stats = retag.apply_lyrics([cand], {str(path): {'name': 'x'}})
    assert stats['not_found'] == 1
    assert not path.with_suffix('.lrc').exists()


def test_a_plain_only_hit_on_a_file_that_has_plain_adds_nothing(
    tmp_path, monkeypatch
):
    """Counted apart from a genuine miss: lrclib answered, there was
    just nothing worth writing."""

    path = _mk(tmp_path, 'song.mp3')
    monkeypatch.setattr(retag, 'time', MagicMock())
    monkeypatch.setattr(
        retag.lyrics_mod,
        'fetch',
        lambda *a, **k: retag.lyrics_mod.Lyrics(plain='texto', synced=None),
    )
    cand = retag.LyricsCandidate(path=str(path), has_embedded=True)
    stats = retag.apply_lyrics([cand], {str(path): {'name': 'x'}})
    assert stats['nothing_to_add'] == 1
    assert stats['not_found'] == 0
    assert not path.with_suffix('.lrc').exists()
