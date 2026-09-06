"""One album, one identity.

Downtify used to derive every album-level field per *track*: the album
artist came from that track's own artist list, the album title and date
came from whichever YouTube Music entry happened to match that track.
Two tracks of the same album could therefore disagree, and a media
server that groups by ``album + albumartist`` (Navidrome, Jellyfin,
Plex) shows one album as two or three.

The concrete failure this module exists to prevent: a track credited to
more than one artist — a feature, a remix credit — used to be tagged
``albumartist = Various Artists`` while its album-mates kept the real
artist, splitting the album down the middle.

So album-level fields are resolved **once per album** here and stamped
onto every track of it, optionally upgraded to curated MusicBrainz data
(canonical title, release/release-group MBIDs, and a compilation flag
that is the *only* thing allowed to produce "Various Artists").
"""

from __future__ import annotations

import re
from collections import Counter
from dataclasses import dataclass, field
from typing import Any, Iterable, Optional

from loguru import logger

from . import musicbrainz
from .musicbrainz import ReleaseIdentity

VARIOUS_ARTISTS = 'Various Artists'

# A group whose primary artists disagree this widely is a genuine
# compilation rather than an album with guests on a few tracks.
_VA_RATIO = 0.5

# Release-title normalisation lives with the rest of it in `musicbrainz`.
base_album_title = musicbrainz.base_album_title


@dataclass
class AlbumIdentity:
    """The album-level fields every track of one album must share."""

    album_name: str = ''
    album_artist: str = ''
    release_date: str = ''
    original_date: str = ''
    track_total: int = 0
    cover_url: str = ''
    release_type: str = ''
    spotify_album_id: str = ''
    # Resolved from MusicBrainz when it answers, otherwise the majority
    # of what the files already carry. Either way every track of the
    # album ends up with the same ones, which is what stops a media
    # server showing one album as several.
    mb_album_id: str = ''
    mb_release_group_id: str = ''
    mb_album_artist_id: str = ''
    mb: Optional[ReleaseIdentity] = None
    members: list[str] = field(default_factory=list)

    @property
    def resolved_by_musicbrainz(self) -> bool:
        return self.mb is not None and bool(self.mb.release_mbid)


def _primary_artist(song: dict[str, Any]) -> str:
    """The lead artist of a track, ignoring featured guests.

    ``artists`` is Spotify's ordered credit list, so the first entry is
    the lead. Falling back to the joined ``artist`` string means
    splitting on the separators Downtify itself writes.
    """

    artists = song.get('artists') or []
    if artists:
        return str(artists[0]).strip()
    joined = str(song.get('artist') or '').strip()
    if not joined:
        return ''
    return re.split(r'\s*[;,&，]\s*', joined)[0].strip()


def group_key(song: dict[str, Any]) -> str:
    """First-phase bucket: which release a track claims to be from.

    Deliberately ignores the artist. Grouping by artist here is what
    made a compilation split into one album per contributor, and it
    would also keep a "Various Artists" mis-tag apart from its own
    album-mates. Buckets are refined afterwards by :func:`group_songs`.
    """

    album_id = str(song.get('spotify_album_id') or '').strip()
    if album_id:
        return f'spotify:{album_id}'
    album = musicbrainz.normalize(
        base_album_title(str(song.get('album_name') or ''))
    )
    if not album:
        return f'single:{song.get("song_id") or song.get("name") or ""}'
    return f'name:{album}'


def _declared_owners(songs: list[dict[str, Any]]) -> set[str]:
    """Distinct album artists the files themselves claim.

    "Various Artists" is excluded on purpose: it is the value Downtify
    used to invent for any track with a guest credit, so it is evidence
    of nothing and must never split a bucket.
    """

    owners = set()
    for song in songs:
        owner = str(song.get('album_artist') or '').strip()
        if owner and owner != VARIOUS_ARTISTS:
            owners.add(musicbrainz.normalize(owner))
    return owners


def group_songs(
    songs: list[dict[str, Any]],
) -> list[tuple[str, list[dict[str, Any]]]]:
    """Group tracks into real albums.

    Phase one buckets by release (:func:`group_key`); phase two splits a
    bucket only when its files disagree about a *real* album artist,
    which is how two different albums that merely share a title
    ("Greatest Hits") stay apart.
    """

    buckets: dict[str, list[dict[str, Any]]] = {}
    for song in songs:
        buckets.setdefault(group_key(song), []).append(song)

    groups: list[tuple[str, list[dict[str, Any]]]] = []
    for key, members in buckets.items():
        owners = _declared_owners(members)
        if len(owners) <= 1:
            groups.append((key, members))
            continue
        split: dict[str, list[dict[str, Any]]] = {}
        for song in members:
            owner = str(song.get('album_artist') or '').strip()
            if not owner or owner == VARIOUS_ARTISTS:
                owner = _primary_artist(song)
            split.setdefault(
                f'{key}|{musicbrainz.normalize(owner)}', []
            ).append(song)
        groups.extend(split.items())
    return groups


def _consensus(values: Iterable[str]) -> str:
    """The most common non-empty value, ties broken by first seen."""

    counts = Counter(v for v in values if v and v.strip())
    if not counts:
        return ''
    return counts.most_common(1)[0][0]


def _album_artist_from_group(songs: list[dict[str, Any]]) -> str:
    """Decide the shared album artist without inventing a compilation.

    A guest credit on one track must never change the album artist; only
    a group whose *lead* artists genuinely disagree is a compilation.
    """

    explicit = _consensus(
        str(s.get('album_artist') or '').strip()
        for s in songs
        if str(s.get('album_artist') or '').strip() != VARIOUS_ARTISTS
    )
    if explicit:
        return explicit
    leads = [_primary_artist(s) for s in songs]
    counts = Counter(lead for lead in leads if lead)
    if not counts:
        return ''
    top, hits = counts.most_common(1)[0]
    if len(songs) > 1 and hits / len(songs) < _VA_RATIO:
        return VARIOUS_ARTISTS
    return top


def _majority_total(totals: list[int]) -> int:
    """The track total most of the album agrees on.

    Taking the maximum instead lets one file from a different edition
    (a deluxe with more tracks) rewrite the total for every one of its
    album-mates. Ties go to the larger, which favours the fuller
    tracklist when the album is genuinely split down the middle.
    """

    if not totals:
        return 0
    counts = Counter(totals)
    most = max(counts.values())
    return max(total for total, n in counts.items() if n == most)


def _consensus_date(dates: Iterable[str]) -> str:
    """The date most of the album agrees on, ties broken by precision.

    Preferring the most precise date outright lets a single file from
    another edition - a reissue, an anniversary pressing - restamp every
    one of its album-mates with that edition's date. So the majority
    wins first; precision only decides between equally common answers.
    """

    values = [str(d or '').strip() for d in dates]
    counts = Counter(v for v in values if v)
    if not counts:
        return ''
    most = max(counts.values())
    return max((v for v, n in counts.items() if n == most), key=len)


def identity_for_group(
    songs: list[dict[str, Any]],
    *,
    use_musicbrainz: bool = True,
) -> AlbumIdentity:
    """Build the shared identity for one album's tracks."""

    titles = [str(s.get('album_name') or '').strip() for s in songs]
    album_name = _consensus(titles)
    album_artist = _album_artist_from_group(songs)
    totals = [
        int(s['album_track_total'])
        for s in songs
        if str(s.get('album_track_total') or '').strip().isdigit()
    ]
    identity = AlbumIdentity(
        album_name=album_name,
        album_artist=album_artist,
        release_date=_consensus_date(
            s.get('release_date') or s.get('year') for s in songs
        ),
        original_date=_consensus_date(s.get('original_date') for s in songs),
        track_total=_majority_total(totals),
        cover_url=_consensus(str(s.get('cover_url') or '') for s in songs),
        release_type=_consensus(
            str(s.get('release_type') or '') for s in songs
        ),
        spotify_album_id=_consensus(
            str(s.get('spotify_album_id') or '') for s in songs
        ),
        mb_album_id=_consensus(str(s.get('mb_album_id') or '') for s in songs),
        mb_release_group_id=_consensus(
            str(s.get('mb_release_group_id') or '') for s in songs
        ),
        mb_album_artist_id=_consensus(
            str(s.get('mb_album_artist_id') or '') for s in songs
        ),
        members=[str(s.get('song_id') or '') for s in songs],
    )

    if identity.mb_album_id:
        # The files already agree on a release id - from Picard, beets,
        # or an earlier pass. That is curation someone already did, and
        # it is stable; a fresh search is not, because several editions
        # of a record score identically and the winner varies between
        # runs. So the majority id wins, the odd file out is pulled onto
        # it, and MusicBrainz is not consulted at all.
        logger.info(
            'Album {!r} already carries release {}; unifying on it',
            identity.album_name,
            identity.mb_album_id,
        )
        return identity

    if use_musicbrainz and album_name and album_artist:
        try:
            release = musicbrainz.lookup_release(
                album_name,
                album_artist,
                identity.track_total,
                identity.release_date,
            )
        except Exception:
            logger.opt(exception=True).info(
                'MusicBrainz lookup crashed for {!r}', album_name
            )
            release = None
        if release is not None and _release_is_credible(
            identity, release, songs
        ):
            identity = _apply_release(identity, release)
    return identity


def _release_is_credible(
    identity: AlbumIdentity,
    release: ReleaseIdentity,
    songs: list[dict[str, Any]],
) -> bool:
    """Reject a MusicBrainz release that contradicts solid local evidence.

    A title search can land on an unrelated release that merely shares a
    name - most damagingly a "Various Artists" compilation - and a single
    loose track is far too little evidence to overturn an album artist
    the files already agree on. So when every track we hold names the
    same lead artist and the release credits someone else, the match is
    treated as wrong rather than authoritative.
    """

    leads = {
        musicbrainz.normalize(_primary_artist(s))
        for s in songs
        if _primary_artist(s)
    }
    if len(leads) != 1:
        return True
    lead = next(iter(leads))
    credit = musicbrainz.normalize(release.artist_credit)
    if not credit or not lead:
        return True
    if lead in credit or credit in lead:
        return True
    logger.info(
        'MusicBrainz release {} credited to {!r} contradicts local lead '
        '{!r} for {!r}; keeping local metadata',
        release.release_mbid,
        release.artist_credit,
        lead,
        identity.album_name,
    )
    return False


def _apply_release(
    identity: AlbumIdentity, release: ReleaseIdentity
) -> AlbumIdentity:
    """Overlay curated MusicBrainz data on a Spotify-derived identity."""

    identity.mb = release
    if release.release_mbid:
        identity.mb_album_id = release.release_mbid
    if release.release_group_mbid:
        identity.mb_release_group_id = release.release_group_mbid
    if release.artist_mbid:
        identity.mb_album_artist_id = release.artist_mbid
    if release.title:
        identity.album_name = release.title
    if release.is_various_artists:
        identity.album_artist = VARIOUS_ARTISTS
    elif release.artist_credit:
        identity.album_artist = release.artist_credit
    if len(release.date or '') > len(identity.release_date or ''):
        identity.release_date = release.date
    if release.original_date:
        identity.original_date = release.original_date
    if release.track_total:
        identity.track_total = release.track_total
    if release.primary_type:
        identity.release_type = release.primary_type
    return identity


def stamp(song: dict[str, Any], identity: AlbumIdentity) -> dict[str, Any]:
    """Return ``song`` with the album's shared identity applied.

    ``album_locked`` tells the YouTube Music enrichment step to stop
    touching album-level fields: a per-track match is exactly what used
    to rewrite one track's album to a different release.
    """

    stamped = dict(song)
    stamped['album_name'] = identity.album_name or stamped.get(
        'album_name', ''
    )
    if identity.album_artist:
        stamped['album_artist'] = identity.album_artist
    if identity.release_date:
        stamped['release_date'] = identity.release_date
        stamped['year'] = identity.release_date[:4]
    if identity.original_date:
        stamped['original_date'] = identity.original_date
    if identity.track_total:
        stamped['album_track_total'] = identity.track_total
    if identity.cover_url and not stamped.get('cover_url'):
        stamped['cover_url'] = identity.cover_url
    if identity.release_type:
        stamped['release_type'] = identity.release_type
    if identity.spotify_album_id:
        stamped['spotify_album_id'] = identity.spotify_album_id

    for key, value in (
        ('mb_album_id', identity.mb_album_id),
        ('mb_release_group_id', identity.mb_release_group_id),
        ('mb_album_artist_id', identity.mb_album_artist_id),
    ):
        if value:
            stamped[key] = value
    release = identity.mb
    if release is not None:
        recording = release.recording_for(str(stamped.get('name') or ''))
        if recording:
            stamped['mb_track_id'] = recording
    stamped['album_locked'] = True
    return stamped


def canonicalize(
    songs: list[dict[str, Any]],
    *,
    use_musicbrainz: bool = True,
) -> tuple[list[dict[str, Any]], dict[str, AlbumIdentity]]:
    """Group ``songs`` by album and stamp each group's shared identity.

    Returns the rewritten rows (input order preserved) and the identity
    applied to each group.
    """

    groups = group_songs(songs)
    identities: dict[str, AlbumIdentity] = {}
    stamped_by_id: dict[int, dict[str, Any]] = {}

    for key, members in groups:
        identity = identity_for_group(members, use_musicbrainz=use_musicbrainz)
        identities[key] = identity
        logger.info(
            'Album identity {}: {!r} by {!r} ({} tracks, mbid={})',
            key,
            identity.album_name,
            identity.album_artist,
            len(members),
            identity.mb_album_id or '-',
        )
        for song in members:
            stamped_by_id[id(song)] = stamp(song, identity)

    return [stamped_by_id[id(song)] for song in songs], identities
