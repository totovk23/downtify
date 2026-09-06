"""Lyrics providers used to enrich downloaded audio files.

Three are implemented and may run together: ``lrclib``
(https://lrclib.net), ``netease`` (music.163.com) and ``qqmusic``
(y.qq.com). None needs credentials. lrclib covers Western catalogue
best; the other two are the ones that carry synced lyrics for Chinese
catalogue, and often hold timestamps lrclib lacks elsewhere too.

The legacy ``genius``/``musixmatch``/``azlyrics`` identifiers from the
spotdl-era UI are accepted as no-ops so existing settings keep
round-tripping cleanly.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any, Optional

import requests
from loguru import logger

LRCLIB_BASE = 'https://lrclib.net/api'
NETEASE_BASE = 'https://music.163.com/api'
QQ_SEARCH_URL = 'https://c.y.qq.com/soso/fcgi-bin/search_for_qq_cp'
QQ_LYRIC_URL = 'https://c.y.qq.com/lyric/fcgi-bin/fcg_query_lyric_new.fcg'

_USER_AGENT = 'Downtify (https://github.com/henriquesebastiao/downtify)'
# music.163.com and y.qq.com both answer 403 to an unknown client and
# want to see a referer from their own site.
_BROWSER_UA = (
    'Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 '
    '(KHTML, like Gecko) Chrome/124.0 Safari/537.36'
)
_NETEASE_HEADERS = {
    'User-Agent': _BROWSER_UA,
    'Referer': 'https://music.163.com/',
}
_QQ_HEADERS = {
    'User-Agent': _BROWSER_UA,
    'Referer': 'https://y.qq.com/',
}

# More than a few seconds apart is a different recording, not a
# different encode of the same one.
_DURATION_SLACK = 8
# Search is fuzzy; a couple of runners-up are worth a lyric lookup when
# the best match turns out to have none stored.
_MAX_CANDIDATES = 3

SUPPORTED_PROVIDERS = {'lrclib', 'netease', 'qqmusic'}


@dataclass
class Lyrics:
    plain: Optional[str] = None
    synced: Optional[str] = None

    def has_any(self) -> bool:
        return bool(self.plain) or bool(self.synced)


def fetch(song: dict[str, Any], providers: list[str]) -> Optional[Lyrics]:
    """Ask each provider in order and keep the best answer.

    Timestamps are the scarce half, so a plain-text hit never ends the
    search: the providers after it still get asked, and the first synced
    result wins. Plain text stays with whoever answered first, since the
    provider order is a preference and the earlier one is the more
    trusted match.
    """

    best: Optional[Lyrics] = None
    for name in providers:
        if name not in SUPPORTED_PROVIDERS:
            continue
        try:
            found = _PROVIDER_FNS[name](song)
        except Exception:
            logger.exception('Lyrics provider {!r} failed', name)
            continue
        if found is None or not found.has_any():
            continue
        if found.synced:
            return _merge(best, found)
        best = best or found
    return best


def _merge(exact: Optional[Lyrics], found: Lyrics) -> Lyrics:
    """Timestamps from ``found``, plain text from whichever has it."""

    plain = (exact.plain if exact else None) or found.plain
    return Lyrics(plain=plain, synced=found.synced)


def _lrclib(song: dict[str, Any]) -> Optional[Lyrics]:
    """The exact lookup, falling back to search for the timestamps.

    ``/api/get`` answers with a single record, and lrclib often holds
    several for the same recording - one of the others may carry the
    timestamps this one lacks. Only the synced half is worth taking from
    it; the exact match keeps its own plain text.
    """

    exact = _fetch_lrclib(song)
    if exact and exact.synced:
        return exact
    found = _search_lrclib(song)
    if found and found.synced:
        return _merge(exact, found)
    return exact or found


def _fetch_lrclib(song: dict[str, Any]) -> Optional[Lyrics]:
    artists = song.get('artists') or []
    title = (song.get('name') or '').strip()
    if not title or not artists:
        return None

    params = {
        'track_name': title,
        'artist_name': artists[0],
    }
    album = (song.get('album_name') or '').strip()
    if album:
        params['album_name'] = album
    duration = song.get('duration') or 0
    if duration:
        params['duration'] = int(duration)

    try:
        response = requests.get(
            f'{LRCLIB_BASE}/get',
            params=params,
            headers={'User-Agent': _USER_AGENT},
            timeout=10,
        )
    except requests.RequestException:
        logger.opt(exception=True).warning('lrclib request failed')
        return None

    if response.status_code == 404:
        return None
    if response.status_code != 200:
        logger.warning(
            'lrclib returned HTTP {} for {!r}', response.status_code, title
        )
        return None

    try:
        data = response.json()
    except ValueError:
        return None

    plain = (data.get('plainLyrics') or '').strip() or None
    synced = (data.get('syncedLyrics') or '').strip() or None
    if not plain and not synced:
        return None
    return Lyrics(plain=plain, synced=synced)


def _search_lrclib(song: dict[str, Any]) -> Optional[Lyrics]:
    """Looser lookup used when the exact endpoint disappoints.

    ``/api/get`` matches on title, artist, album *and* duration at once,
    so it answers 404 whenever any of them disagrees with lrclib's copy -
    a different edition, a remaster a few seconds longer. It also returns
    just one record, which may be the plain-text copy of a track lrclib
    also holds synced under another release. Search matches on title and
    artist alone; among the takes close enough in duration to be the same
    recording, a synced one wins, then the closest duration.
    """

    artists = song.get('artists') or []
    title = (song.get('name') or '').strip()
    if not title or not artists:
        return None
    try:
        response = requests.get(
            f'{LRCLIB_BASE}/search',
            params={'track_name': title, 'artist_name': artists[0]},
            headers={'User-Agent': _USER_AGENT},
            timeout=10,
        )
        response.raise_for_status()
        results = response.json()
    except (requests.RequestException, ValueError):
        logger.opt(exception=True).debug('lrclib search failed for {}', title)
        return None
    if not isinstance(results, list) or not results:
        return None

    results = [r for r in results if isinstance(r, dict)]
    duration = int(song.get('duration') or 0)
    if duration:
        # More than a few seconds apart is a different recording, not a
        # different encode of the same one.
        results = [
            r
            for r in results
            if abs(int(r.get('duration') or 0) - duration) <= 8
        ]
        results.sort(key=lambda r: abs(int(r.get('duration') or 0) - duration))
    if not results:
        return None

    # A record with timestamps beats a closer-fitting one without them:
    # plain text we can already get from the exact lookup, timestamps are
    # what the caller came here for.
    best = next(
        (r for r in results if (r.get('syncedLyrics') or '').strip()),
        results[0],
    )
    plain = (best.get('plainLyrics') or '').strip() or None
    synced = (best.get('syncedLyrics') or '').strip() or None
    if not plain and not synced:
        return None
    return Lyrics(plain=plain, synced=synced)


# ── Candidate matching shared by the search-based providers ──────────
#
# lrclib is looked up by exact metadata; NetEase and QQ only offer a
# fuzzy text search, so their hits have to be sifted before one is
# trusted enough to pull lyrics from.


@dataclass
class _Candidate:
    """One search hit, normalized across providers."""

    ref: str
    duration: int = 0
    artists: list[str] = field(default_factory=list)


def _norm(text: str) -> str:
    """Casefold and drop everything that is not a letter or digit.

    Keeps CJK intact - the point is to make ``Da Silva`` and
    ``da-silva`` compare equal without touching scripts that have no
    case to fold.
    """

    return ''.join(c for c in text.casefold() if c.isalnum())


def _artist_matches(candidate: _Candidate, wanted: str) -> bool:
    key = _norm(wanted)
    if not key:
        return True
    return any(
        key in _norm(a) or _norm(a) in key for a in candidate.artists if a
    )


def _rank(
    candidates: list[_Candidate], song: dict[str, Any]
) -> list[_Candidate]:
    """The hits plausibly of this same recording, closest first.

    Duration is the hard filter when we know it - it is what separates a
    single from its live cut or its radio edit. Artist name only breaks
    ties, because the same artist is filed under a Latin name on one
    service and a Chinese one on the other; it becomes the filter only
    when there is no duration to go on.
    """

    duration = int(song.get('duration') or 0)
    artists = song.get('artists') or []
    wanted = artists[0] if artists else ''

    if not duration:
        return [c for c in candidates if _artist_matches(c, wanted)]

    close = [
        c for c in candidates if abs(c.duration - duration) <= _DURATION_SLACK
    ]
    close.sort(
        key=lambda c: (
            not _artist_matches(c, wanted),
            abs(c.duration - duration),
        )
    )
    return close


_TIMESTAMP_RE = re.compile(r'^\s*\[\d+:\d{2}(?:[.:]\d+)?\]')
# LRC header tags: [ti:...], [ar:...], [offset:0]. QQ ships them and a
# player would show them as a first line of gibberish.
_ID_TAG_RE = re.compile(r'^\s*\[[a-zA-Z]+:[^\]]*\]\s*$')


def _split_lrc(text: str) -> Optional[Lyrics]:
    """Read an LRC blob into its synced and plain halves.

    NetEase and QQ return one field whether or not it carries
    timestamps, so which half we got is decided by looking at it.
    """

    lines = [
        line
        for line in (text or '').splitlines()
        if line.strip() and not _ID_TAG_RE.match(line)
    ]
    if not lines:
        return None
    if not any(_TIMESTAMP_RE.match(line) for line in lines):
        return Lyrics(plain='\n'.join(lines).strip() or None)

    synced = '\n'.join(lines).strip()
    stripped = [
        _TIMESTAMP_RE.sub('', line).strip()
        for line in lines
        if _TIMESTAMP_RE.match(line)
    ]
    plain = '\n'.join(line for line in stripped if line).strip()
    return Lyrics(plain=plain or None, synced=synced or None)


def _first_stored(
    candidates: list[_Candidate],
    load: Any,
    provider: str,
) -> Optional[Lyrics]:
    """Lyrics of the best candidate that actually has some stored.

    A search hit is not a promise of lyrics - both services happily
    return a track and then answer the lyric endpoint with nothing - so
    the runners-up get a turn before the provider gives up.
    """

    for candidate in candidates[:_MAX_CANDIDATES]:
        try:
            found = load(candidate.ref)
        except (requests.RequestException, ValueError):
            logger.opt(exception=True).debug(
                '{} lyric lookup failed for {}', provider, candidate.ref
            )
            return None
        if found and found.has_any():
            return found
    return None


# ── NetEase Cloud Music ──────────────────────────────────────────────


def _netease(song: dict[str, Any]) -> Optional[Lyrics]:
    title = (song.get('name') or '').strip()
    artists = song.get('artists') or []
    if not title:
        return None
    query = ' '.join([title, artists[0]]) if artists else title
    try:
        response = requests.get(
            f'{NETEASE_BASE}/cloudsearch/pc',
            params={'s': query, 'type': 1, 'limit': 10, 'offset': 0},
            headers=_NETEASE_HEADERS,
            timeout=10,
        )
        response.raise_for_status()
        payload = response.json()
    except (requests.RequestException, ValueError):
        logger.opt(exception=True).debug('netease search failed for {}', title)
        return None

    hits = ((payload or {}).get('result') or {}).get('songs') or []
    candidates = [
        _Candidate(
            ref=str(hit.get('id')),
            # NetEase reports the length in milliseconds.
            duration=round(int(hit.get('dt') or 0) / 1000),
            artists=[a.get('name') or '' for a in (hit.get('ar') or [])],
        )
        for hit in hits
        if isinstance(hit, dict) and hit.get('id')
    ]
    return _first_stored(_rank(candidates, song), _netease_lyric, 'netease')


def _netease_lyric(song_id: str) -> Optional[Lyrics]:
    response = requests.get(
        f'{NETEASE_BASE}/song/lyric',
        params={'id': song_id, 'lv': 1, 'kv': 1, 'tv': -1},
        headers=_NETEASE_HEADERS,
        timeout=10,
    )
    response.raise_for_status()
    payload = response.json() or {}
    return _split_lrc(((payload.get('lrc') or {}).get('lyric')) or '')


# ── QQ Music ─────────────────────────────────────────────────────────


def _qqmusic(song: dict[str, Any]) -> Optional[Lyrics]:
    title = (song.get('name') or '').strip()
    artists = song.get('artists') or []
    if not title:
        return None
    query = ' '.join([title, artists[0]]) if artists else title
    try:
        response = requests.get(
            QQ_SEARCH_URL,
            params={
                'w': query,
                'format': 'json',
                'p': 1,
                'n': 10,
                't': 0,
                'cr': 1,
                'new_json': 1,
            },
            headers=_QQ_HEADERS,
            timeout=10,
        )
        response.raise_for_status()
        payload = response.json()
    except (requests.RequestException, ValueError):
        logger.opt(exception=True).debug('qqmusic search failed for {}', title)
        return None

    hits = (((payload or {}).get('data') or {}).get('song') or {}).get(
        'list'
    ) or []
    candidates = [
        _Candidate(
            ref=str(hit.get('songmid')),
            # QQ reports the length in whole seconds.
            duration=int(hit.get('interval') or 0),
            artists=[a.get('name') or '' for a in (hit.get('singer') or [])],
        )
        for hit in hits
        if isinstance(hit, dict) and hit.get('songmid')
    ]
    return _first_stored(_rank(candidates, song), _qq_lyric, 'qqmusic')


def _qq_lyric(song_mid: str) -> Optional[Lyrics]:
    response = requests.get(
        QQ_LYRIC_URL,
        params={
            'songmid': song_mid,
            'format': 'json',
            'nobase64': 1,
            'g_tk': 5381,
        },
        headers=_QQ_HEADERS,
        timeout=10,
    )
    response.raise_for_status()
    payload = response.json() or {}
    # -1901 is QQ's way of saying it has the track but no lyrics.
    if payload.get('code'):
        return None
    return _split_lrc(payload.get('lyric') or '')


_PROVIDER_FNS = {
    'lrclib': _lrclib,
    'netease': _netease,
    'qqmusic': _qqmusic,
}
