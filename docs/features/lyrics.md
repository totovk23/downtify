---
icon: lucide/mic-vocal
---

# Lyrics

Downtify can download lyrics and embed them directly into audio files at download time.

## Enabling lyrics

Lyrics are **enabled by default**. You can toggle them in **Settings → Lyrics → Download lyrics**.

## Providers

Three providers are active, and any combination of them can be enabled at once in **Settings → Lyrics**. None requires an API key or an account.

| Provider | Best at |
|----------|---------|
| **[lrclib](https://lrclib.net)** | Western catalogue; a free, open, community-maintained database |
| **NetEase Cloud Music** (`netease`) | Broad coverage, strong on Chinese catalogue |
| **QQ Music** (`qqmusic`) | Chinese catalogue |

Either kind of lyric may come back:

- **Plain lyrics** — static text, embedded as standard lyrics tags
- **Synced lyrics** — time-coded LRC format, embedded as a separate tag and also saved as a `.lrc` sidecar file alongside the audio

### How the providers combine

Timestamps are the scarce half: no service has synced lyrics for everything, and a track that is plain-only on one is often synced on another.

So a plain-text hit does **not** end the search. Every enabled provider is asked in the listed order, and the **first synced result wins**. Only if none of them has timestamps does Downtify settle for plain text — taken from whichever provider answered first, since the order is a preference.

Within lrclib the same rule applies twice over: its exact lookup returns a single record, so when that record has no timestamps its looser search is tried too, in case the same recording is stored synced under another release.

### Matching

lrclib is queried with the track title, primary artist, album name and duration. NetEase and QQ only offer a fuzzy text search, so their hits are sifted before one is trusted: a hit more than 8 seconds away from the track's real length is a different recording (a live cut, a radio edit) and is discarded. The artist name only breaks ties, because the same artist is filed under a Latin name on one service and a Chinese one on the other.

## Embedding

| Format | Plain lyrics tag | Synced lyrics tag |
|--------|-----------------|------------------|
| MP3 | `USLT` (ID3) | `USLT` with timestamps |
| FLAC | `LYRICS` (Vorbis comment) | `LYRICS` with LRC content |
| M4A | `©lyr` | `©lyr` with LRC content |
| OGG / OPUS | `LYRICS` (Vorbis comment) | `LYRICS` with LRC content |

## Sidecar .lrc file

When synced lyrics are available, Downtify also saves a `.lrc` file next to the audio file with the same base name. This lets media players that support external lyrics files (like Jellyfin or certain portable players) show the time-synced lyrics independently of the embedded tags.

## Fallback behaviour

If no provider has the track, the download continues normally — the audio file is saved without lyrics. No error is raised. A provider that is down or fails is logged and skipped; the rest still get their turn.

## Legacy providers

Settings saved by an earlier version of Downtify may still list `genius`, `musixmatch` or `azlyrics`. These are **no-ops** — they are accepted so old settings keep loading, but they fetch nothing and are no longer offered in the UI.
