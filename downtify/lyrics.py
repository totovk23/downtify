"""Lyrics providers used to enrich downloaded audio files.

Currently only ``lrclib`` (https://lrclib.net) is implemented. The legacy
``genius``/``musixmatch``/``azlyrics`` identifiers from the spotdl-era UI
are accepted as no-ops so existing settings keep round-tripping cleanly.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Optional

import requests
from loguru import logger

LRCLIB_BASE = 'https://lrclib.net/api'
_USER_AGENT = 'Downtify (https://github.com/henriquesebastiao/downtify)'

SUPPORTED_PROVIDERS = {'lrclib'}


@dataclass
class Lyrics:
    plain: Optional[str] = None
    synced: Optional[str] = None

    def has_any(self) -> bool:
        return bool(self.plain) or bool(self.synced)


def fetch(song: dict[str, Any], providers: list[str]) -> Optional[Lyrics]:
    """Try each provider in order; return the first successful match."""

    for name in providers:
        if name not in SUPPORTED_PROVIDERS:
            continue
        try:
            result = _PROVIDER_FNS[name](song)
            if result is None and name == 'lrclib':
                result = _search_lrclib(song)
        except Exception:
            logger.exception('Lyrics provider {!r} failed', name)
            continue
        if result and result.has_any():
            return result
    return None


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
    """Looser lookup for when the exact endpoint finds nothing.

    ``/api/get`` matches on title, artist, album *and* duration at once,
    so it answers 404 whenever any of them disagrees with lrclib's copy -
    a different edition, a remaster a few seconds longer. Search matches
    on title and artist alone, then the closest duration wins.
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

    duration = int(song.get('duration') or 0)
    if duration:
        results = [r for r in results if isinstance(r, dict)]
        results.sort(key=lambda r: abs(int(r.get('duration') or 0) - duration))
        # More than a few seconds apart is a different recording, not a
        # different encode of the same one.
        if abs(int(results[0].get('duration') or 0) - duration) > 8:
            return None

    best = results[0]
    plain = (best.get('plainLyrics') or '').strip() or None
    synced = (best.get('syncedLyrics') or '').strip() or None
    if not plain and not synced:
        return None
    return Lyrics(plain=plain, synced=synced)


_PROVIDER_FNS = {
    'lrclib': _fetch_lrclib,
}
