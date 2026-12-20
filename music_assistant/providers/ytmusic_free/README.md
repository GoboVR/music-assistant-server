# YT Music Free (`ytmusic_free`)

Anonymous YouTube Music provider for Music Assistant 2.11.0 with synced and plain lyrics.
It needs **no account, no login, no cookie, no username and no PO token server**.

Audio streams are resolved with [yt-dlp](https://github.com/yt-dlp/yt-dlp) and
[Deno](https://deno.com) (the same approach as the `music-importer` project). Search and
metadata use anonymous public YouTube Music pages through `ytmusicapi`.

## Features

- Search tracks, albums, artists and public playlists.
- Browse artists (top tracks, albums/singles) and albums (track lists).
- Public playlist tracks.
- Similar tracks (radio / endless mix source) and similar artists.
- Add a public playlist or album by URL or ID: paste a YouTube Music / YouTube link
  (`music.youtube.com`, `youtube.com`, `youtu.be`, watch/playlist/browse/channel links)
  or a raw ID (`PL...`, `OLAK5uy_...`, `MPREb_...`, `UC...`, video ID) into Music
  Assistant search and add the result to the library.
- Best available audio quality, chosen from the anonymous YouTube streams that yt-dlp
  can extract (about 128 kbps M4A/AAC or Opus/WebM). M4A/AAC is preferred by default
  because its bitrate is equal to the best Opus stream and it has wider player support.
- SponsorBlock support: non-music parts of music videos (spoken intro, skits, silence)
  are cut out of playback. Public SponsorBlock data for the `music_offtopic` category is
  fetched anonymously and cached in memory for 12 hours.
- Metadata and cover art from YouTube Music thumbnails (upgraded to a high resolution
  when possible) with an iTunes artwork fallback.
- Synced (LRC) and plain lyrics with automatic multi-source fallback and an on-disk
  cache. Exposed through Music Assistant's `lyrics` and `lrc_lyrics` track metadata
  and the provider's `ProviderFeature.LYRICS` flag.
- No personal library, likes, uploads, history or private playlists (those need an
  account).

## Install

### Hearth overlay on the official image (recommended, updates with Music Assistant)

This is how the provider is set up on the home server. It keeps the official
`ghcr.io/music-assistant/server:latest` image, so Hearth can update Music Assistant
normally. At container start a small entrypoint installs the provider and applies the
three core patches; `patch_core.py` is best-effort and logs a warning if a newer Music
Assistant changes those code patterns, so Music Assistant still starts.

Copy `docker/ytmusic_free/overlay/entrypoint.sh`, `patch_core.py` and
`ensure_ytdlp.sh` plus a copy of this provider folder (`provider/`) and a working
`bin/yt-dlp` into `/home/jarvis/docker/music-assistant/ytmusic_free_overlay/`, then
use `docker/ytmusic_free/hearth-overlay-compose.example.yml` with
`hearth app apply music-assistant -f ...`. Hearth keeps the image reference on the
official `:latest` tag, shows normal updates, and recreates the container with the
same overlay when it updates.

### Custom Docker image (pinned base)

The custom image is based on `ghcr.io/music-assistant/server:2.11.0`, adds the
provider, bundles yt-dlp (latest release) and copies Deno from the base image (ffmpeg
is already present in the base image). Because it is pinned to 2.11.0 and is a local
image, Hearth will not offer Music Assistant updates for it.

Build from the repository root:

```bash
docker build -f docker/ytmusic_free/Dockerfile -t ytmusic-free:2.11.0 .
```

Run it in place of the official image (sample in
`docker/ytmusic_free/docker-compose.example.yml`):

```yaml
services:
  music-assistant:
    image: ytmusic-free:2.11.0
    container_name: music-assistant
    restart: unless-stopped
    network_mode: host
    environment:
      - LOG_LEVEL=info
    volumes:
      - /home/jarvis/docker/music-assistant/data:/data
      - /DATA/Media/Music:/media:ro
```

The image overlays three small core changes from this fork on the 2.11.0 code base
(`constants.py`, `helpers/uri.py`, `controllers/music/controller.py`) so that pasted
YouTube Music links in Music Assistant search resolve to `ytmusic_free` (the stock
search path strips `/` from the query). Keep the base image pinned to 2.11.0 when
building the custom image. The Hearth overlay applies the same changes at container
start, so it can follow newer Music Assistant images.

Inside the container the bundled binaries are in `/app/ytmusic_free/bin`. At provider
startup they are copied to the writable data directory `<data>/ytmusic_free/bin` so
they can self-update without rebuilding the image.

### Manual / development install

1. Copy `music_assistant/providers/ytmusic_free` into
   `music_assistant/providers/ytmusic_free` of a Music Assistant 2.11.0 checkout.
2. The base image already has `ytmusicapi==1.12.3` (also listed in `manifest.json`).
3. Put `yt-dlp` and `deno` on `PATH` or point to them with the optional environment
   variables `YTMUSIC_FREE_YTDLP` and `YTMUSIC_FREE_DENO`.

## Settings

There are no required setup fields. Adding the provider finishes immediately.

| Key | Default | Description |
| --- | --- | --- |
| `lyrics_enabled` | on | Fetch synced/plain lyrics and attach them to tracks. |
| `sponsorblock_enabled` | on | Cut non-music parts (`music_offtopic`) out of tracks with SponsorBlock data. |
| `stream_quality` | `best` | `best` picks the highest-bitrate audio, preferring M4A/AAC; `m4a` starts with M4A/AAC. |
| `auto_update_ytdlp` | on | Advanced. Check weekly for a new yt-dlp release and update safely in the background. |

## Lyrics fallback

Order of sources:

1. **LRCLIB** (`https://lrclib.net/api/search`) — matched on normalized title,
   artist, album and duration.
2. **SimpMusic Lyrics API** — anonymous public endpoint, matched by title/artist and
   duration.
3. **YouTube Music's own lyrics** tab, fetched anonymously through `ytmusicapi`.
4. **Better Lyrics** (`https://lyrics-api.boidu.dev/getLyrics`, TTML parsed to LRC).

Matching is strict: titles are normalized, artist tokens must match, and durations
must agree within 5 seconds (LRCLIB/SimpMusic) before a result is accepted. Mismatches
are rejected and the next source is tried. Synced lyrics keep line-level LRC
timestamps; word-level tags are stripped. Plain lyrics are derived from synced lyrics
when a source only has LRC.

Results are cached on disk in `<data>/ytmusic_free/` (found results for 30 days,
"not found" for 7 days), so repeated plays do not hit the lyrics services again.

## Streams, retries and limits

- Stream lookup runs `yt-dlp -j` as a subprocess with Deno as the JavaScript runtime,
  with a 20 s socket timeout and a 120 s overall timeout. It asks for the `visionos`
  player client first (working M4A audio URLs), with `web_embedded` and `tv_simply`
  as fallbacks; yt-dlp's default `tv_samsung` client returns URLs that YouTube
  rejects with HTTP 403.
- Default selector: `bestaudio[ext=m4a]/bestaudio[ext=webm]/bestaudio/best` (M4A/AAC
  preferred, then WebM/Opus, then anything best); with the M4A setting:
  `bestaudio[ext=m4a]/bestaudio/best`.
- At most 2 concurrent stream lookups (`max_concurrent_streams = 2`) and at least
  1 second between lookups. Resolved URLs are cached until shortly before they expire.
- Transient yt-dlp failures are retried up to 3 times with backoff. Rate-limit/bot-check
  errors are logged clearly and raised as `RateLimited` with a 30 s backoff. Private,
  removed or region-blocked videos raise `UnplayableMediaError`. Errors never crash
  Music Assistant.
- `StreamDetails.is_realtime` is set because YouTube throttles delivery to roughly
  playback rate.
- SponsorBlock: when a video has `music_offtopic` skip segments, the provider returns a
  custom stream instead of the direct URL. A small ffmpeg filter graph keeps the music
  ranges, drops the rest, and outputs 16-bit PCM (44.1 kHz stereo) for Music Assistant.
  Seeking uses the trimmed duration. SponsorBlock failures or timeouts are ignored, so
  the track still plays normally. Synced lyrics keep their original timestamps, so they
  may be offset by the cut intro.

## Updating yt-dlp and Deno

The provider checks once per day whether updates are due and updates in the
background: **yt-dlp weekly**, **Deno every 30 days**. A download is validated by
running `--version`; the swap is atomic and the old binary is kept as `*.bak`. If the
new binary fails validation, the backup is restored and the old working binary stays
in place. An update failure only logs a warning.

Manual controls:

- Force an early check: delete `<data>/ytmusic_free/bin/ytdlp_last_update` (or
  `deno_last_update`) and restart the provider. The background check runs about 5
  minutes after startup and then every 6 hours.
- Re-seed from the image: stop the container, delete `<data>/ytmusic_free/bin/yt-dlp`
  and `yt-dlp.bak` (or `deno`/`deno.bak`), and start it again. The bundled binary is
  copied back from `/app/ytmusic_free/bin`.
- Disable automatic updates with the advanced `auto_update_ytdlp` setting.
- Override binary paths with `YTMUSIC_FREE_YTDLP` / `YTMUSIC_FREE_DENO`.

## Known limits

- Anonymous YouTube audio is about 128 kbps (Opus/WebM or AAC/M4A); Premium-only
  high-bitrate streams need an account and are not used.
- Private, members-only, age-restricted or region-blocked videos cannot be played.
- YouTube can rate-limit or bot-check the server IP. The provider retries, backs off
  and logs the reason, but playback can still fail until the limit clears or yt-dlp
  updates.
- Lyrics depend on public third-party endpoints (LRCLIB, SimpMusic, Better Lyrics) and
  on YouTube Music's anonymous lyrics tab; an endpoint can change or be unavailable.
  Obscure tracks may have no lyrics.
- Only public data is supported: no personal library, likes, uploads, history,
  private playlists, podcasts or audiobooks.
- Radio is exposed through Music Assistant's similar-tracks / endless-mix features
  (`get_similar_tracks` and `get_similar_artists`); there is no separate provider
  radio item.
