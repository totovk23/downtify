"""Curated release identity from MusicBrainz.

Downtify's album metadata comes from Spotify (structure: which tracks,
in which order) and YouTube Music (gap filling). Neither gives a stable
release *identity*, so media servers have to guess whether two files
belong to the same album by comparing strings — and the strings are not
consistent across tracks. This module adds the missing identity: the
MusicBrainz release (and release-group) MBIDs, plus the canonical
release title / artist credit / date that every track of an album must
share.

Two lookup paths, tried in order:

* :func:`lookup_release` — search by artist + title + track count. Free,
  no credentials, resolves the vast majority of commercial catalogue.
* :func:`lookup_by_fingerprint` — AcoustID audio fingerprint of an
  actual file, for the cases metadata search cannot resolve. Needs
  ``fpcalc`` (Chromaprint) on PATH and a client key in
  ``DOWNTIFY_ACOUSTID_KEY``; silently inactive without them.

Results are cached in sqlite so re-running a download or a retag over
the same library does not re-query the API.
"""

from __future__ import annotations

import json
import os
import re
import sqlite3
import subprocess
import time
import unicodedata
from dataclasses import asdict, dataclass, field
from pathlib import Path
from threading import Lock
from typing import Any, Optional

import requests
from loguru import logger

from . import __version__

_MB_BASE = 'https://musicbrainz.org/ws/2'
_ACOUSTID_URL = 'https://api.acoustid.org/v2/lookup'
_TIMEOUT = 20  # seconds

# MusicBrainz asks for at most one request per second from a given
# client, and refuses requests without a descriptive User-Agent.
# Exceeding either gets the caller blocked, so both are non-negotiable.
_MIN_INTERVAL = 1.05
# MusicBrainz answers a client that is going too fast with 503, so those
# are retried with growing backoff rather than believed.
_RETRY_STATUS = {429, 503}
_MAX_RETRIES = 4
_BACKOFF_BASE = 2.0
_USER_AGENT = (
    f'Downtify/{__version__} ( https://github.com/fracarma/downtify )'
)

_rate_lock = Lock()
_last_request_time = 0.0

_cache_lock = Lock()
_cache_conn: Optional[sqlite3.Connection] = None

# Sentinels telling "never looked up" apart from "looked up, no match".
_UNCACHED = object()
_MISS = object()

# Bump whenever ReleaseIdentity's fields change: cached rows are that
# dataclass serialised, so a stale row would come back missing the new
# field and silently answer with a default.
_CACHE_SCHEMA = 3

# A release whose track count differs from ours by more than this is a
# different edition (deluxe, box set) rather than a near-miss, so it is
# not worth scoring.
_MAX_TRACK_DELTA = 2

_SCORE_TITLE = 40
_SCORE_ARTIST = 30
_SCORE_EXACT_TRACKS = 20
_SCORE_YEAR = 10
# Below this, the candidate is not trustworthy enough to overwrite what
# Spotify already told us.
_MIN_SCORE = 60

# Edition suffixes ("... (Deluxe Version)", "... - Remastered") are not
# part of a release title in MusicBrainz, so searching with one attached
# finds nothing at all.
_EDITION_NOISE = re.compile(
    r'\s*[\(\[][^\)\]]*\b('
    r'deluxe|expanded|remaster(?:ed)?|edition|version|explicit|'
    r'bonus|anniversary|reissue|special'
    r')\b[^\)\]]*[\)\]]',
    re.IGNORECASE,
)
_TRAILING_EDITION = re.compile(
    r'\s*[-–—]\s*\b('
    r'deluxe|expanded|remaster(?:ed)?|edition|version|explicit|'
    r'bonus|anniversary|reissue|special'
    r')\b.*$',
    re.IGNORECASE,
)


def base_album_title(name: str) -> str:
    """Strip edition suffixes so editions of one release look alike."""

    cleaned = _EDITION_NOISE.sub('', name or '')
    cleaned = _TRAILING_EDITION.sub('', cleaned)
    return re.sub(r'\s+', ' ', cleaned).strip() or (name or '').strip()


@dataclass
class ReleaseIdentity:
    """One album's curated identity, shared by every track in it."""

    release_mbid: str = ''
    release_group_mbid: str = ''
    artist_mbid: str = ''
    title: str = ''
    artist_credit: str = ''
    date: str = ''
    track_total: int = 0
    # "Compilation" (a greatest-hits or remix record) and "credited to
    # Various Artists" are different things: a greatest-hits album by one
    # artist is a compilation that still belongs to that artist. Only the
    # second may ever change an album artist.
    is_compilation: bool = False
    is_various_artists: bool = False
    # The release group's first release date. Taggers write it to ID3
    # TDOR / Vorbis ORIGINALDATE, and Navidrome takes an album's date
    # from there in preference to the per-track date - so a track
    # missing it lands in an album of its own.
    original_date: str = ''
    primary_type: str = ''
    # track title (normalized) -> recording MBID
    recording_mbids: dict[str, str] = field(default_factory=dict)
    source: str = 'musicbrainz'

    def recording_for(self, title: str) -> str:
        return self.recording_mbids.get(normalize(title), '')


def normalize(text: str) -> str:
    """Lowercase, strip accents and parenthetical noise for matching."""

    if not text:
        return ''
    nfkd = unicodedata.normalize('NFKD', text)
    stripped = ''.join(ch for ch in nfkd if unicodedata.category(ch) != 'Mn')
    folded = stripped.casefold()
    folded = re.sub(r'\s*[\(\[][^\)\]]*[\)\]]', '', folded)
    folded = re.sub(r'\b(feat\.?|ft\.?|with)\b.*', '', folded)
    folded = re.sub(r'[^\w\s]', ' ', folded)
    return re.sub(r'\s+', ' ', folded).strip()


# ── cache ──────────────────────────────────────────────────────────
def _cache_path() -> Path:
    data_dir = Path(os.getenv('DOWNTIFY_DATA_DIR', '').strip() or '/data')
    try:
        data_dir.mkdir(parents=True, exist_ok=True)
    except OSError:
        data_dir = Path.home() / '.cache' / 'downtify'
        data_dir.mkdir(parents=True, exist_ok=True)
    return data_dir / 'musicbrainz.sqlite'


def _cache() -> Optional[sqlite3.Connection]:
    global _cache_conn
    if _cache_conn is not None:
        return _cache_conn
    try:
        conn = sqlite3.connect(str(_cache_path()), check_same_thread=False)
        conn.execute(
            'CREATE TABLE IF NOT EXISTS release_cache ('
            'key TEXT PRIMARY KEY, payload TEXT NOT NULL, '
            'created_at REAL NOT NULL)'
        )
        conn.commit()
    except sqlite3.Error:
        logger.opt(exception=True).warning(
            'MusicBrainz cache unavailable; running uncached'
        )
        return None
    _cache_conn = conn
    return _cache_conn


def _cache_get(key: str) -> Any:
    """Return the cached identity, ``_MISS`` for a cached failure, or
    ``_UNCACHED`` when the key has never been looked up.

    A resolved miss is worth remembering: without it, every retag pass
    re-queries MusicBrainz for the same unidentifiable album.
    """

    conn = _cache()
    if conn is None:
        return _UNCACHED
    with _cache_lock:
        try:
            row = conn.execute(
                'SELECT payload FROM release_cache WHERE key = ?',
                (key,),
            ).fetchone()
        except sqlite3.Error:
            return _UNCACHED
    if row is None:
        return _UNCACHED
    try:
        payload = json.loads(row[0])
    except (TypeError, ValueError):
        return _UNCACHED
    if payload is None:
        return _MISS
    try:
        return ReleaseIdentity(**payload)
    except TypeError:
        # A row written by a different schema version; re-fetch instead
        # of crashing on the unexpected shape.
        return _UNCACHED


def _cache_put(key: str, value: Optional[ReleaseIdentity]) -> None:
    conn = _cache()
    if conn is None:
        return
    payload = json.dumps(asdict(value) if value else None)
    with _cache_lock:
        try:
            conn.execute(
                'INSERT OR REPLACE INTO release_cache '
                '(key, payload, created_at) VALUES (?, ?, ?)',
                (key, payload, time.time()),
            )
            conn.commit()
        except sqlite3.Error:
            logger.opt(exception=True).debug('MB cache write failed')


# ── HTTP ───────────────────────────────────────────────────────────
def _throttle() -> None:
    global _last_request_time
    with _rate_lock:
        delta = time.monotonic() - _last_request_time
        if delta < _MIN_INTERVAL:
            time.sleep(_MIN_INTERVAL - delta)
        _last_request_time = time.monotonic()


def _get(url: str, params: dict[str, Any]) -> Optional[dict[str, Any]]:
    """GET a MusicBrainz endpoint, or ``None`` if the request failed.

    ``None`` means *we do not know*, never *no such release*: MusicBrainz
    answers a rate-limited client with 503, and treating that as "this
    album does not exist" would cache a permanent false negative for an
    album that is right there in the database.
    """

    for attempt in range(_MAX_RETRIES):
        _throttle()
        try:
            response = requests.get(
                url,
                params={**params, 'fmt': 'json'},
                headers={'User-Agent': _USER_AGENT},
                timeout=_TIMEOUT,
            )
        except Exception:
            logger.opt(exception=True).info(
                'MusicBrainz request failed: {}', url
            )
            return None
        if response.status_code in _RETRY_STATUS:
            backoff = _BACKOFF_BASE * (2**attempt)
            logger.info(
                'MusicBrainz {} (rate limited); retrying in {:.1f}s',
                response.status_code,
                backoff,
            )
            time.sleep(backoff)
            continue
        try:
            response.raise_for_status()
            return response.json()
        except Exception:
            logger.opt(exception=True).info(
                'MusicBrainz response unusable: {}', url
            )
            return None
    logger.warning(
        'MusicBrainz still rate limiting after {} attempts: {}',
        _MAX_RETRIES,
        url,
    )
    return None


def _lucene_escape(text: str) -> str:
    return re.sub(r'([+\-&|!(){}\[\]^"~*?:\\/])', r'\\\1', text or '')


# ── scoring ────────────────────────────────────────────────────────
def _year_of(date: str) -> str:
    date = (date or '').strip()
    return date[:4] if len(date) >= 4 and date[:4].isdigit() else ''


def _artist_credit_of(release: dict[str, Any]) -> str:
    credits = release.get('artist-credit') or []
    parts: list[str] = []
    for credit in credits:
        if not isinstance(credit, dict):
            continue
        artist = credit.get('artist') or {}
        parts.append(credit.get('name') or artist.get('name') or '')
        parts.append(credit.get('joinphrase') or '')
    return ''.join(parts).strip()


def _first_artist_mbid(release: dict[str, Any]) -> str:
    for credit in release.get('artist-credit') or []:
        if isinstance(credit, dict):
            artist = credit.get('artist') or {}
            if artist.get('id'):
                return str(artist['id'])
    return ''


def _track_count_of(release: dict[str, Any]) -> int:
    count = release.get('track-count')
    if isinstance(count, int) and count > 0:
        return count
    total = 0
    for medium in release.get('media') or []:
        if isinstance(medium, dict):
            total += int(medium.get('track-count') or 0)
    return total


def _is_compilation(release: dict[str, Any]) -> bool:
    """True only for genuine various-artists compilations.

    A featured guest on one track does not make an album a compilation —
    that mistake is exactly what splits albums in a media server.
    """

    group = release.get('release-group') or {}
    secondary = group.get('secondary-types') or []
    return any(
        str(kind).strip().lower() == 'compilation' for kind in secondary
    )


def _is_various_artists(release: dict[str, Any]) -> bool:
    """True only when the release is credited to Various Artists.

    The single piece of evidence allowed to set an album artist to
    "Various Artists". A guest credit is not, and neither is the
    compilation secondary type: most compilations belong to one artist.
    """

    return normalize(_artist_credit_of(release)) == 'various artists'


def _score(
    release: dict[str, Any],
    album: str,
    artist: str,
    track_total: int,
    year: str,
) -> int:
    score = 0
    if normalize(release.get('title', '')) == normalize(album):
        score += _SCORE_TITLE
    credit = _artist_credit_of(release)
    if normalize(credit) == normalize(artist):
        score += _SCORE_ARTIST
    elif normalize(artist) and normalize(artist) in normalize(credit):
        score += _SCORE_ARTIST // 2
    count = _track_count_of(release)
    if track_total and count == track_total:
        score += _SCORE_EXACT_TRACKS
    elif track_total and abs(count - track_total) <= _MAX_TRACK_DELTA:
        score += _SCORE_EXACT_TRACKS // 2
    if year and _year_of(release.get('date', '')) == year:
        score += _SCORE_YEAR
    return score


def _identity_from_release(
    release: dict[str, Any],
) -> ReleaseIdentity:
    group = release.get('release-group') or {}
    recordings: dict[str, str] = {}
    for medium in release.get('media') or []:
        if not isinstance(medium, dict):
            continue
        for track in medium.get('tracks') or []:
            if not isinstance(track, dict):
                continue
            recording = track.get('recording') or {}
            title = track.get('title') or recording.get('title') or ''
            mbid = recording.get('id') or ''
            if title and mbid:
                recordings.setdefault(normalize(title), str(mbid))
    return ReleaseIdentity(
        release_mbid=str(release.get('id') or ''),
        release_group_mbid=str(group.get('id') or ''),
        artist_mbid=_first_artist_mbid(release),
        title=str(release.get('title') or ''),
        artist_credit=_artist_credit_of(release),
        date=str(release.get('date') or group.get('first-release-date') or ''),
        track_total=_track_count_of(release),
        is_compilation=_is_compilation(release),
        is_various_artists=_is_various_artists(release),
        original_date=str(group.get('first-release-date') or ''),
        primary_type=str(group.get('primary-type') or '').lower(),
        recording_mbids=recordings,
    )


def _fetch_release_detail(mbid: str) -> Optional[ReleaseIdentity]:
    payload = _get(
        f'{_MB_BASE}/release/{mbid}',
        {'inc': 'recordings+artist-credits+release-groups'},
    )
    if not payload:
        return None
    return _identity_from_release(payload)


# ── public API ─────────────────────────────────────────────────────
def lookup_release(
    album: str,
    artist: str,
    track_total: int = 0,
    year: str = '',
) -> Optional[ReleaseIdentity]:
    """Resolve one album to its MusicBrainz release identity."""

    album = (album or '').strip()
    artist = (artist or '').strip()
    if not album or not artist:
        return None

    key = '|'.join([
        f'search-v{_CACHE_SCHEMA}',
        normalize(artist),
        normalize(album),
        str(track_total),
    ])
    cached = _cache_get(key)
    if cached is not _UNCACHED:
        return None if cached is _MISS else cached

    # MusicBrainz stores the release title without the store's edition
    # suffix, so search with the base title.
    search_title = base_album_title(album)
    base_query = (
        f'release:"{_lucene_escape(search_title)}" '
        f'AND artist:"{_lucene_escape(artist)}"'
    )
    query = base_query
    if track_total:
        query += f' AND tracks:{track_total}'
    payload = _get(f'{_MB_BASE}/release', {'query': query, 'limit': 10})
    if payload is None:
        # The lookup never happened; say so instead of poisoning the
        # cache with a miss this album does not deserve.
        return None
    releases = payload.get('releases') or []
    if not releases and track_total:
        # The track count is the least reliable input we have (deluxe
        # editions, bonus tracks), so retry without it before giving up.
        payload = _get(
            f'{_MB_BASE}/release', {'query': base_query, 'limit': 10}
        )
        if payload is None:
            return None
        releases = payload.get('releases') or []

    best: Optional[dict[str, Any]] = None
    best_score = 0
    for release in releases:
        if not isinstance(release, dict):
            continue
        score = _score(
            release, search_title, artist, track_total, _year_of(year)
        )
        if score > best_score:
            best, best_score = release, score

    if best is None or best_score < _MIN_SCORE:
        logger.info(
            'MusicBrainz: no confident release for {!r} by {!r} '
            '(best score {})',
            album,
            artist,
            best_score,
        )
        _cache_put(key, None)
        return None

    identity = _fetch_release_detail(str(best.get('id') or ''))
    if identity is None:
        identity = _identity_from_release(best)
    logger.info(
        'MusicBrainz: {!r} by {!r} -> release {} ({}, score {})',
        album,
        artist,
        identity.release_mbid,
        identity.title,
        best_score,
    )
    _cache_put(key, identity)
    return identity


def acoustid_enabled() -> bool:
    """True when both halves of the fingerprint path are available.

    AcoustID's terms ask every application that calls ``/v2/lookup``
    directly to register its own client key, so Downtify ships without
    one instead of borrowing another project's.
    """

    return bool(_acoustid_key()) and bool(_fpcalc_binary())


def _acoustid_key() -> str:
    return os.getenv('DOWNTIFY_ACOUSTID_KEY', '').strip()


def _fpcalc_binary() -> str:
    candidate = os.getenv('DOWNTIFY_FPCALC', '').strip() or 'fpcalc'
    try:
        subprocess.run(
            [candidate, '-version'],
            capture_output=True,
            timeout=10,
            check=True,
        )
    except (OSError, subprocess.SubprocessError):
        return ''
    return candidate


def _fingerprint(path: Path) -> Optional[tuple[int, str]]:
    binary = _fpcalc_binary()
    if not binary:
        return None
    try:
        proc = subprocess.run(
            [binary, '-json', str(path)],
            capture_output=True,
            timeout=60,
            check=True,
        )
        data = json.loads(proc.stdout.decode('utf-8', 'replace'))
    except (OSError, subprocess.SubprocessError, ValueError):
        logger.opt(exception=True).info('fpcalc failed for {}', path)
        return None
    duration = int(float(data.get('duration') or 0))
    fingerprint = str(data.get('fingerprint') or '')
    if not duration or not fingerprint:
        return None
    return duration, fingerprint


def lookup_by_fingerprint(
    path: Path,
) -> Optional[ReleaseIdentity]:
    """Identify a file by its audio fingerprint via AcoustID."""

    if not acoustid_enabled():
        return None
    printed = _fingerprint(path)
    if printed is None:
        return None
    duration, fingerprint = printed
    _throttle()
    try:
        response = requests.post(
            _ACOUSTID_URL,
            data={
                'client': _acoustid_key(),
                'duration': duration,
                'fingerprint': fingerprint,
                'meta': 'releasegroups+releases+compress',
            },
            headers={'User-Agent': _USER_AGENT},
            timeout=_TIMEOUT,
        )
        response.raise_for_status()
        payload = response.json()
    except Exception:
        logger.opt(exception=True).info('AcoustID lookup failed for {}', path)
        return None

    if payload.get('status') != 'ok':
        return None
    for result in payload.get('results') or []:
        if not isinstance(result, dict):
            continue
        for recording in result.get('recordings') or []:
            if not isinstance(recording, dict):
                continue
            for release in recording.get('releases') or []:
                if isinstance(release, dict) and release.get('id'):
                    identity = _fetch_release_detail(str(release['id']))
                    if identity is not None:
                        logger.info(
                            'AcoustID: {} -> release {}',
                            path.name,
                            identity.release_mbid,
                        )
                        return identity
    return None
