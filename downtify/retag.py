"""Repair album identity across an already-downloaded library.

Fixing the tagging path only helps future downloads; everything already
on disk keeps whatever inconsistent album fields it was written with.
This module re-reads a library, regroups it into real albums, resolves
each album's identity once (MusicBrainz, with an AcoustID fingerprint
fallback for the files metadata search cannot place), and rewrites only
the album-level fields.

Two deliberate constraints:

* **Dry run by default.** ``plan`` computes the change set and touches
  nothing; ``apply_plan`` is the only thing that writes.
* **Surgical writes.** Unlike :func:`downtify.downloader.embed_metadata`,
  which rebuilds a tag from a freshly downloaded song row (and drops
  existing cover art in the process), this writer sets album title,
  album artist, date, track total and the MusicBrainz identifiers, and
  leaves title, artists, cover art and lyrics exactly as they are.
"""

from __future__ import annotations

import json
import re
import time
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Optional

from loguru import logger
from mutagen import File as MutagenFile
from mutagen.flac import FLAC
from mutagen.id3 import ID3, TALB, TDOR, TDRC, TPE2, TRCK, TXXX, UFID
from mutagen.mp3 import MP3
from mutagen.mp4 import MP4, MP4FreeForm
from mutagen.oggopus import OggOpus
from mutagen.oggvorbis import OggVorbis

from . import album as album_mod
from . import lyrics as lyrics_mod
from . import musicbrainz
from .downloader import embed_lyrics

AUDIO_SUFFIXES = {
    '.mp3',
    '.m4a',
    '.mp4',
    '.aac',
    '.flac',
    '.ogg',
    '.oga',
    '.opus',
}

# Fields this tool is allowed to rewrite. Everything else in the file is
# out of scope on purpose.
_ALBUM_FIELDS = (
    'album_name',
    'album_artist',
    'release_date',
    'original_date',
    'album_track_total',
    'mb_album_id',
    'mb_release_group_id',
    'mb_album_artist_id',
    'mb_track_id',
)


@dataclass
class FileChange:
    """One file's proposed album-level rewrite."""

    path: str
    before: dict[str, Any] = field(default_factory=dict)
    after: dict[str, Any] = field(default_factory=dict)

    @property
    def changed(self) -> bool:
        return any(
            self.before.get(k) != self.after.get(k)
            for k in _ALBUM_FIELDS
            if self.after.get(k)
        )

    def diff(self) -> dict[str, dict[str, Any]]:
        return {
            k: {'antes': self.before.get(k), 'despues': self.after.get(k)}
            for k in _ALBUM_FIELDS
            if self.after.get(k) and self.before.get(k) != self.after.get(k)
        }


@dataclass
class RetagPlan:
    """The full change set for one library scan."""

    root: str
    changes: list[FileChange] = field(default_factory=list)
    albums: dict[str, dict[str, Any]] = field(default_factory=dict)

    @property
    def pending(self) -> list[FileChange]:
        return [c for c in self.changes if c.changed]

    def to_json(self) -> str:
        return json.dumps(
            {
                'root': self.root,
                'archivos': len(self.changes),
                'porCambiar': len(self.pending),
                'albums': self.albums,
                'cambios': [
                    {'path': c.path, 'diff': c.diff()} for c in self.pending
                ],
                'aplicado': False,
            },
            ensure_ascii=False,
            indent=2,
        )


# ── reading ────────────────────────────────────────────────────────
def _first(value: Any) -> str:
    if isinstance(value, (list, tuple)):
        return str(value[0]) if value else ''
    return '' if value is None else str(value)


def _split_track(raw: str) -> tuple[str, str]:
    raw = (raw or '').strip()
    if '/' in raw:
        head, _, tail = raw.partition('/')
        return head.strip(), tail.strip()
    return raw, ''


def _read_id3(audio: Any) -> dict[str, Any]:
    tags = audio.tags
    if tags is None:
        return {}

    def txxx(desc: str) -> str:
        frame = tags.get(f'TXXX:{desc}')
        return str(frame.text[0]) if frame and frame.text else ''

    def text(key: str) -> str:
        frame = tags.get(key)
        return str(frame.text[0]) if frame and frame.text else ''

    number, total = _split_track(text('TRCK'))
    return {
        'name': text('TIT2'),
        'artist': text('TPE1'),
        'album_name': text('TALB'),
        'album_artist': text('TPE2'),
        'release_date': text('TDRC'),
        'original_date': text('TDOR'),
        'track_number': number,
        'album_track_total': total,
        'mb_album_id': txxx('MusicBrainz Album Id'),
        'mb_release_group_id': txxx('MusicBrainz Release Group Id'),
        'mb_album_artist_id': txxx('MusicBrainz Album Artist Id'),
        'mb_track_id': txxx('MusicBrainz Track Id'),
        'spotify_album_id': txxx('Downtify Album Id'),
    }


def _read_mp4(audio: Any) -> dict[str, Any]:
    def freeform(name: str) -> str:
        values = audio.get(f'----:com.apple.iTunes:{name}') or []
        if not values:
            return ''
        raw = values[0]
        data = bytes(raw) if isinstance(raw, MP4FreeForm) else raw
        return (
            data.decode('utf-8', 'replace')
            if isinstance(data, (bytes, bytearray))
            else str(data)
        )

    trkn = audio.get('trkn') or []
    number, total = ('', '')
    if trkn and isinstance(trkn[0], tuple):
        number = str(trkn[0][0] or '')
        total = str(trkn[0][1] or '')
    return {
        'name': _first(audio.get('\xa9nam')),
        'artist': _first(audio.get('\xa9ART')),
        'album_name': _first(audio.get('\xa9alb')),
        'album_artist': _first(audio.get('aART')),
        'release_date': _first(audio.get('\xa9day')),
        'original_date': freeform('ORIGINALDATE'),
        'track_number': number,
        'album_track_total': total,
        'mb_album_id': freeform('MusicBrainz Album Id'),
        'mb_release_group_id': freeform('MusicBrainz Release Group Id'),
        'mb_album_artist_id': freeform('MusicBrainz Album Artist Id'),
        'mb_track_id': freeform('MusicBrainz Track Id'),
        'spotify_album_id': freeform('Downtify Album Id'),
    }


def _read_vorbis(audio: Any) -> dict[str, Any]:
    def get(key: str) -> str:
        return _first(audio.get(key) or audio.get(key.upper()))

    return {
        'name': get('title'),
        'artist': get('artist'),
        'album_name': get('album'),
        'album_artist': get('albumartist'),
        'release_date': get('date'),
        'original_date': get('originaldate'),
        'track_number': get('tracknumber'),
        'album_track_total': get('tracktotal'),
        'mb_album_id': get('musicbrainz_albumid'),
        'mb_release_group_id': get('musicbrainz_releasegroupid'),
        'mb_album_artist_id': get('musicbrainz_albumartistid'),
        'mb_track_id': get('musicbrainz_trackid'),
        'spotify_album_id': get('downtify_albumid'),
    }


def read_tags(path: Path) -> Optional[dict[str, Any]]:
    """Read the album-relevant tags of one file into a song-shaped dict."""

    suffix = path.suffix.lower()
    try:
        if suffix == '.mp3':
            row = _read_id3(MP3(str(path), ID3=ID3))
        elif suffix in {'.m4a', '.mp4', '.aac'}:
            row = _read_mp4(MP4(str(path)))
        elif suffix == '.flac':
            row = _read_vorbis(FLAC(str(path)))
        elif suffix in {'.ogg', '.oga'}:
            row = _read_vorbis(OggVorbis(str(path)))
        elif suffix == '.opus':
            row = _read_vorbis(OggOpus(str(path)))
        else:
            return None
    except Exception:
        logger.opt(exception=True).warning('Could not read tags from {}', path)
        return None
    if not row:
        return None
    # Tags hand back strings; the resolved identity carries ints. Without
    # coercing here, "12" != 12 makes every file look changed on every
    # run, so a second retag would rewrite the whole library for nothing.
    for numeric in ('track_number', 'album_track_total'):
        raw = str(row.get(numeric) or '').strip()
        row[numeric] = int(raw) if raw.isdigit() and int(raw) > 0 else ''

    try:
        info = MutagenFile(str(path))
        row['duration'] = int(getattr(info.info, 'length', 0) or 0)
    except Exception:
        row['duration'] = 0

    artist = row.get('artist') or ''
    row['artists'] = [a.strip() for a in artist.split(';') if a.strip()] or (
        [artist] if artist else []
    )
    row['path'] = str(path)
    row['song_id'] = str(path)
    return row


# ── planning ───────────────────────────────────────────────────────
def scan(root: Path) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    for path in sorted(root.rglob('*')):
        if not path.is_file() or path.suffix.lower() not in AUDIO_SUFFIXES:
            continue
        row = read_tags(path)
        if row is not None:
            rows.append(row)
    return rows


def _fingerprint_rescue(
    rows: list[dict[str, Any]],
    identity: album_mod.AlbumIdentity,
) -> Optional[album_mod.AlbumIdentity]:
    """Identify an album by fingerprinting one of its files.

    Only used when metadata search failed, since it costs a full audio
    read per attempt.
    """

    if identity.resolved_by_musicbrainz or not musicbrainz.acoustid_enabled():
        return None
    for row in rows[:3]:
        try:
            release = musicbrainz.lookup_by_fingerprint(Path(row['path']))
        except Exception:
            logger.opt(exception=True).info(
                'AcoustID rescue failed for {}', row.get('path')
            )
            release = None
        if release is not None:
            return release
    return None


def plan(
    root: Path,
    *,
    use_musicbrainz: bool = True,
    use_fingerprint: bool = True,
) -> RetagPlan:
    """Compute the album-level change set for ``root`` without writing."""

    rows = scan(root)
    logger.info('Retag scan: {} audio files under {}', len(rows), root)

    result = RetagPlan(root=str(root))
    for key, members in album_mod.group_songs(rows):
        identity = album_mod.identity_for_group(
            members, use_musicbrainz=use_musicbrainz
        )
        if use_fingerprint:
            rescued = _fingerprint_rescue(members, identity)
            if rescued is not None:
                identity = album_mod._apply_release(identity, rescued)
        result.albums[key] = {
            'album': identity.album_name,
            'albumArtist': identity.album_artist,
            'fecha': identity.release_date,
            'tracks': len(members),
            'mbid': identity.mb_album_id,
        }
        for row in members:
            after = album_mod.stamp(row, identity)
            result.changes.append(
                FileChange(
                    path=row['path'],
                    before={k: row.get(k) for k in _ALBUM_FIELDS},
                    after={k: after.get(k) for k in _ALBUM_FIELDS},
                )
            )
    return result


# ── writing ────────────────────────────────────────────────────────
def _write_id3(path: Path, after: dict[str, Any]) -> None:
    audio = MP3(str(path), ID3=ID3)
    if audio.tags is None:
        audio.add_tags()
    tags = audio.tags
    if after.get('album_name'):
        tags.setall('TALB', [TALB(encoding=3, text=after['album_name'])])
    if after.get('album_artist'):
        tags.setall('TPE2', [TPE2(encoding=3, text=after['album_artist'])])
    if after.get('release_date'):
        tags.setall('TDRC', [TDRC(encoding=3, text=after['release_date'])])
    if after.get('original_date'):
        # Navidrome reads an album's date from TDOR when it is present,
        # so leaving it inconsistent splits the album even once title,
        # artist and MBID all agree.
        tags.setall('TDOR', [TDOR(encoding=3, text=after['original_date'])])
    existing = tags.get('TRCK')
    number = _split_track(str(existing.text[0]) if existing else '')[0]
    total = after.get('album_track_total')
    if number and total:
        tags.setall('TRCK', [TRCK(encoding=3, text=f'{number}/{total}')])
    for field_name, desc in (
        ('mb_album_id', 'MusicBrainz Album Id'),
        ('mb_release_group_id', 'MusicBrainz Release Group Id'),
        ('mb_album_artist_id', 'MusicBrainz Album Artist Id'),
        ('mb_track_id', 'MusicBrainz Track Id'),
    ):
        value = after.get(field_name)
        if value:
            tags.delall(f'TXXX:{desc}')
            tags.add(TXXX(encoding=3, desc=desc, text=str(value)))
    if after.get('mb_track_id'):
        tags.delall('UFID:http://musicbrainz.org')
        tags.add(
            UFID(
                owner='http://musicbrainz.org',
                data=str(after['mb_track_id']).encode(),
            )
        )
    audio.save(v2_version=3)


def _write_mp4(path: Path, after: dict[str, Any]) -> None:
    audio = MP4(str(path))
    if after.get('album_name'):
        audio['\xa9alb'] = after['album_name']
    if after.get('album_artist'):
        audio['aART'] = [after['album_artist']]
    if after.get('release_date'):
        audio['\xa9day'] = after['release_date']
    if after.get('original_date'):
        audio['----:com.apple.iTunes:ORIGINALDATE'] = [
            MP4FreeForm(str(after['original_date']).encode('utf-8'))
        ]
    trkn = audio.get('trkn') or []
    total = after.get('album_track_total')
    if trkn and isinstance(trkn[0], tuple) and total:
        audio['trkn'] = [(trkn[0][0], int(total))]
    for field_name, desc in (
        ('mb_album_id', 'MusicBrainz Album Id'),
        ('mb_release_group_id', 'MusicBrainz Release Group Id'),
        ('mb_album_artist_id', 'MusicBrainz Album Artist Id'),
        ('mb_track_id', 'MusicBrainz Track Id'),
    ):
        value = after.get(field_name)
        if value:
            audio[f'----:com.apple.iTunes:{desc}'] = [
                MP4FreeForm(str(value).encode('utf-8'))
            ]
    audio.save()


def _write_vorbis(path: Path, after: dict[str, Any], audio: Any) -> None:
    if after.get('album_name'):
        audio['album'] = after['album_name']
    if after.get('album_artist'):
        audio['albumartist'] = after['album_artist']
    if after.get('release_date'):
        audio['date'] = after['release_date']
    if after.get('original_date'):
        audio['originaldate'] = str(after['original_date'])
    if after.get('album_track_total'):
        audio['tracktotal'] = str(after['album_track_total'])
    for field_name, key in (
        ('mb_album_id', 'MUSICBRAINZ_ALBUMID'),
        ('mb_release_group_id', 'MUSICBRAINZ_RELEASEGROUPID'),
        ('mb_album_artist_id', 'MUSICBRAINZ_ALBUMARTISTID'),
        ('mb_track_id', 'MUSICBRAINZ_TRACKID'),
    ):
        value = after.get(field_name)
        if value:
            audio[key] = str(value)
    audio.save()


def apply_change(change: FileChange) -> bool:
    """Write one file's album-level fields. Returns True when written."""

    path = Path(change.path)
    if not path.exists():
        logger.warning('Retag: file vanished before write: {}', path)
        return False
    suffix = path.suffix.lower()
    try:
        if suffix == '.mp3':
            _write_id3(path, change.after)
        elif suffix in {'.m4a', '.mp4', '.aac'}:
            _write_mp4(path, change.after)
        elif suffix == '.flac':
            _write_vorbis(path, change.after, FLAC(str(path)))
        elif suffix in {'.ogg', '.oga'}:
            _write_vorbis(path, change.after, OggVorbis(str(path)))
        elif suffix == '.opus':
            _write_vorbis(path, change.after, OggOpus(str(path)))
        else:
            return False
    except Exception:
        logger.opt(exception=True).error('Retag write failed for {}', path)
        return False
    return True


def apply_plan(plan_obj: RetagPlan) -> dict[str, int]:
    """Apply every pending change. This is the only writing entry point."""

    written = 0
    failed = 0
    for change in plan_obj.pending:
        if apply_change(change):
            written += 1
        else:
            failed += 1
    logger.info('Retag applied: {} written, {} failed', written, failed)
    return {'written': written, 'failed': failed}


def write_report(plan_obj: RetagPlan, path: Path, applied: bool) -> None:
    payload = json.loads(plan_obj.to_json())
    payload['aplicado'] = applied
    payload['detalle'] = [asdict(c) for c in plan_obj.pending]
    path.write_text(
        json.dumps(payload, ensure_ascii=False, indent=2), encoding='utf-8'
    )
    logger.info('Retag report written to {}', path)


# ── lyrics backfill ────────────────────────────────────────────────
# lrclib is a free community service; pace the backfill so a few
# hundred lookups stay neighbourly.
_LYRICS_MIN_INTERVAL = 0.3


@dataclass
class LyricsCandidate:
    """A file that has no synced lyrics beside it."""

    path: str
    has_embedded: bool = False
    has_sidecar: bool = False
    got_synced: bool = False
    got_plain: bool = False

    @property
    def resolved(self) -> bool:
        return self.got_synced or self.got_plain


_LRC_TIMESTAMP = re.compile(r'\[\d{1,2}:\d{2}(?:[.:]\d{1,3})?\]')


def _embedded_lyrics(path: Path) -> str:
    """The lyrics text stored in the file's tag, empty when there is none."""

    try:
        audio = MutagenFile(str(path))
    except Exception:
        return ''
    tags = getattr(audio, 'tags', None)
    if not tags:
        return ''
    try:
        for key in tags.keys():
            name = str(key).lower()
            if name.startswith('uslt') or name in {
                'lyrics',
                '\xa9lyr',
                'unsyncedlyrics',
            }:
                value = tags[key]
                text = getattr(value, 'text', value)
                if isinstance(text, list):
                    text = text[0] if text else ''
                return str(text)
    except Exception:
        return ''
    return ''


def _is_synced(text: str) -> bool:
    """True when the text carries LRC timestamps.

    This is how a media server decides whether lyrics can follow along,
    so it is also how we decide whether a file still needs work.
    """

    return bool(_LRC_TIMESTAMP.search(text or ''))


def _has_embedded_lyrics(path: Path) -> bool:
    try:
        audio = MutagenFile(str(path))
    except Exception:
        return False
    tags = getattr(audio, 'tags', None)
    if not tags:
        return False
    try:
        keys = [str(k).lower() for k in tags.keys()]
    except Exception:
        return False
    return any(
        k.startswith('uslt') or k in {'lyrics', '\xa9lyr', 'unsyncedlyrics'}
        for k in keys
    )


def lyrics_candidates(rows: list[dict[str, Any]]) -> list[LyricsCandidate]:
    """Files whose embedded lyrics are not synced.

    The tag is what matters, not the sidecar: media servers read lyrics
    from the tag and decide they are synced by finding timestamps there,
    so a file with a .lrc beside it but plain text inside still needs
    work. Files that already carry a sidecar are resolved from it
    offline. Nothing is fetched here - a dry run stays offline, so the
    count is of candidates, not of hits.
    """

    out: list[LyricsCandidate] = []
    for row in rows:
        path = Path(row['path'])
        embedded = _embedded_lyrics(path)
        if _is_synced(embedded):
            continue
        out.append(
            LyricsCandidate(
                path=str(path),
                has_embedded=bool(embedded),
                has_sidecar=path.with_suffix('.lrc').exists(),
            )
        )
    return out


def apply_lyrics(
    candidates: list[LyricsCandidate],
    rows_by_path: dict[str, dict[str, Any]],
    providers: Optional[list[str]] = None,
) -> dict[str, int]:
    """Give each candidate synced lyrics in its tag. Writes to disk.

    A sidecar that is already there is used as-is, so a library that has
    been through this once costs no requests the second time.
    """

    providers = providers or ['lrclib']
    stats = {
        'from_sidecar': 0,
        'synced': 0,
        'plain_only': 0,
        # lrclib had only plain lyrics for a file that already has them:
        # a hit, but nothing worth writing.
        'nothing_to_add': 0,
        'not_found': 0,
        'failed': 0,
    }
    for candidate in candidates:
        path = Path(candidate.path)
        if not path.exists():
            stats['failed'] += 1
            continue

        sidecar = path.with_suffix('.lrc')
        if candidate.has_sidecar:
            try:
                text = sidecar.read_text(encoding='utf-8')
            except OSError:
                text = ''
            if _is_synced(text):
                try:
                    embed_lyrics(path, lyrics_mod.Lyrics(synced=text))
                except Exception:
                    logger.opt(exception=True).warning(
                        'Could not embed lyrics into {}', path.name
                    )
                    stats['failed'] += 1
                    continue
                candidate.got_synced = True
                stats['from_sidecar'] += 1
                continue

        row = rows_by_path.get(candidate.path)
        if row is None:
            stats['failed'] += 1
            continue
        time.sleep(_LYRICS_MIN_INTERVAL)
        try:
            found = lyrics_mod.fetch(row, providers)
        except Exception:
            logger.opt(exception=True).warning(
                'Lyrics lookup crashed for {}', path.name
            )
            stats['failed'] += 1
            continue
        if found is None or not found.has_any():
            stats['not_found'] += 1
            continue
        if not found.synced and candidate.has_embedded:
            # Plain lyrics are already in the tag; nothing to write.
            stats['nothing_to_add'] += 1
            continue

        candidate.got_synced = bool(found.synced)
        candidate.got_plain = bool(found.plain)
        try:
            embed_lyrics(path, found)
        except Exception:
            logger.opt(exception=True).warning(
                'Could not write lyrics for {}', path.name
            )
            stats['failed'] += 1
            continue
        stats['synced' if found.synced else 'plain_only'] += 1
    return stats
