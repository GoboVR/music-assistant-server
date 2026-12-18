# Morning Report — YT Music Free (`ytmusic_free`)

Date: 2026-12-18
Fork: <https://github.com/GoboVR/music-assistant-server> (branch `ytmusic-free`, base Music Assistant 2.11.0 commit `dd04057`)
Commits: `2ce3f31` (provider), `9eb9980` (streaming/lyrics/URL hardening), plus the docs commit containing this report and the provider README.

## What is done

- New anonymous provider **YT Music Free** (`ytmusic_free`) in `music_assistant/providers/ytmusic_free/`, with the stock `ytmusic` provider left untouched.
- No account, login, cookie, username, API key or PO token server. Search/metadata use anonymous public YouTube Music through `ytmusicapi`; audio uses `yt-dlp` + Deno.
- Synced and plain lyrics with fallback chain **LRCLIB → SimpMusic → YouTube Music lyrics → Better Lyrics**, strict title/artist/duration matching and an on-disk cache (30 days found, 7 days not found).
- Custom Dockerfile at `docker/ytmusic_free/Dockerfile`, example compose file at `docker/ytmusic_free/docker-compose.example.yml`, provider README at `music_assistant/providers/ytmusic_free/README.md`.
- Docker image built on **DELL**: `ytmusic-free:2.11.0` (based on `ghcr.io/music-assistant/server:2.11.0`, built from the source at commit `9eb9980`; image ID `a031305a628f`). It is still on DELL.
- **Updated deployment (2026-12-18):** live Music Assistant on jarvis now runs the official `ghcr.io/music-assistant/server:latest` image with the ytmusic_free startup overlay, applied through Hearth (revision 3). This keeps Hearth's normal Music Assistant update checks and updates working. The provider still must be added once in the Music Assistant UI. See "Live Hearth deployment" below.

## Verified on the throwaway container on DELL

Test container: `ma-ytfree-test` on port 18095 with data directory `/home/gobo/tmp/ma-ytfree-data` (now cleaned up). Checks were run against the Music Assistant API and the provider classes.

Working:

- Provider loads with no setup fields and reports features `search`, `similar_tracks`, `similar_artists`, `artist_albums`, `artist_toptracks`, `lyrics`.
- Search returns tracks, albums, artists and playlists.
- Browse: album track lists, artist top tracks, artist albums and public playlist tracks.
- Similar tracks / radio source, similar artists, and adding tracks, albums and public playlists to the library.
- Pasted YouTube Music / YouTube links and raw IDs in search: playlist URL/ID, album URL/ID and track URL all resolved. The album URL returned the existing library album (name matched, item id was the library id because that album was already in the test library).
- Lyrics via the Music Assistant API:
  - "Never Gonna Give You Up" → LRCLIB, synced (`plain_len` 1927, `lrc_len` 2564).
  - "Punjab" by Babbu Maan (`uAXQit1uOSA`) → LRCLIB miss, then **SimpMusic**, synced (`plain_len` 1955, `lrc_len` 2450); server log: `Lyrics for Punjab by Babbu Maan found on SimpMusic (synced)`.
  - Lyrics cache including "not found" was exercised directly (Nyan Cat EX cached as not found).
- Failure handling: an invalid track ID returned HTTP 404 `MediaNotFound` and the provider stayed loaded; a nonsense search returned unrelated tracks without crashing. yt-dlp/ytmusicapi errors are converted to typed Music Assistant errors with retries and rate-limit backoff.
- Streams: yt-dlp resolved `audio/mp4` (M4A/AAC, ~129 kbps, 44.1 kHz) and the URLs returned HTTP 206 with valid MP4/ISO-BMFF headers (`0000001866747970…`) and audio bytes for Take On Me (`djV11Xbc914`), Bohemian Rhapsody (`fJ9rUzIMcZQ`) and Uptown Funk (`OPf0YbXqDm0`). Earlier in testing Never Gonna Give You Up, Take On Me and Bohemian Rhapsody also returned 206 WebM audio. Caveat below about intermittent 403s.
- Lint/type: `ruff==0.16.5 check` passed the provider and the three modified core files; mypy passed the provider (4 source files, no issues). Repo pre-commit hooks were not run.

Not fully exercised / known gaps:

- The YouTube Music-own-lyrics and Better Lyrics branches are implemented and wired into the chain, but the live tests only needed LRCLIB and SimpMusic, so those two fallback branches were not individually exercised against the live endpoints.
- No-network / timeout behaviour was reviewed in code but not simulated in a live test.
- **Intermittent YouTube 403:** after a long series of automated lookups from the DELL test IP, some freshly resolved googlevideo media URLs returned HTTP 403 on the first fetch, while a new extraction for the same video succeeded moments later. This looks like YouTube rate-limiting/bot-checking the test IP or URL edge rather than a code bug; still, it can happen in use. The provider retries resolution, backs off on rate limits and logs clearly, and resolved URLs are cached until shortly before expiry (so if YouTube invalidates a cached URL before expiry, a provider/container restart clears the cache). Also, playback stops working if YouTube invalidates a cached URL; restarting clears it.

## Decisions made

- Domain/name: `ytmusic_free` / "YT Music Free"; branch `ytmusic-free`; pinned to Music Assistant 2.11.0 (`dd04057`).
- Anonymous `ytmusicapi` for search/browse/metadata; `yt-dlp` subprocess with `--js-runtimes deno:…` for streams. Binaries are bundled in the image under `/app/ytmusic_free/bin`, seeded to `<data>/ytmusic_free/bin`, and self-update (yt-dlp weekly, Deno every 30 days) with validation, atomic swap and `.bak` restore. Update failures only log a warning.
- M4A/AAC is preferred by default (`bestaudio[ext=m4a]/bestaudio[ext=webm]/bestaudio/best`) because its bitrate equals the best Opus stream, it has wider player support and some WebM URLs returned 403 while M4A worked. The yt-dlp `User-Agent` is passed to ffmpeg via `StreamDetails.extra_input_args`.
- Lyrics matching: normalized title/artist, album preference and duration tolerance of 5 seconds; mismatches advance to the next source. Synced lyrics keep line timestamps; plain lyrics are derived when only synced exists. Cache is in `<data>/ytmusic_free/`.
- No `setup_flow.py`: adding the provider needs no fields. `multi_instance` is false.
- No personal library, likes, uploads, history or private playlists.
- Three small core fork changes are needed because stock Music Assistant 2.11.0 strips `/` from pasted links and rejects `OLAK5uy_` album IDs: `constants.py` (`ytmusic` in shareable URL providers), `helpers/uri.py` (`OLAK5uy_` valid), `controllers/music/controller.py` (candidate domains `ytmusic_free`, `ytmusic`). The Dockerfile overlays these on the 2.11.0 base; the base image is pinned to 2.11.0.

## Live Hearth deployment (done)

On jarvis, `/home/jarvis/docker/music-assistant/ytmusic_free_overlay/` holds the provider, the three overlay scripts and a bundled `yt-dlp` binary. The Hearth compose entrypoint mounts that folder at `/opt/ytmusic-free:ro`, installs the provider and applies the three core patches at every container start, then starts Music Assistant through its normal entrypoint. The image line stays `ghcr.io/music-assistant/server:latest`.

- Hearth check after rollout: `hearth app info music-assistant --json` shows the official image, version 2.11.0, no registry error.
- Startup log showed the provider installed, all three core patches applied, and yt-dlp seeded into `/data/ytmusic_free/bin/yt-dlp`.
- Hearth revision 3 is the change; rollback with `hearth app revert music-assistant 2`.
- Hearth updates work normally: `hearth app update music-assistant --check --json`, then `hearth app update music-assistant --yes`. After an update the overlay runs again at container start. If a future Music Assistant changes the patched core code, `patch_core.py` logs a warning and skips that patch; the server still starts and the provider still works, but pasted-link search may need a patch update.
- Add the provider once in the Music Assistant UI: **Settings → Providers → Add Provider → YT Music Free** (no fields needed).
- The overlay scripts live in the fork at `docker/ytmusic_free/overlay/`, with an example compose file at `docker/ytmusic_free/hearth-overlay-compose.example.yml`.

## Original custom-image deploy plan (not used for live, kept for reference)

The image is already built on DELL as `ytmusic-free:2.11.0`. This custom-image path was tested on DELL but was not used on jarvis, because a local image pinned to 2.11.0 stops Hearth update checks; the Hearth overlay above keeps updates.

1. Copy the image from DELL to jarvis's local Docker and load it:

   ```bash
   ssh dell 'docker save ytmusic-free:2.11.0 | gzip' | gunzip -c | docker load
   docker image inspect ytmusic-free:2.11.0 --format '{{.Id}} {{.RepoTags}}'
   ```

   Expected ID starts with `a031305a628f` and tag is `ytmusic-free:2.11.0`. (Alternative: save to a file on DELL, `scp` it to jarvis, then `gunzip -c file.tar.gz | docker load`.)

2. Back up the live compose file and check the current image line:

   ```bash
   cp /home/jarvis/docker/music-assistant/hearth-compose.yml \
      /home/jarvis/docker/music-assistant/hearth-compose.yml.bak-20261218
   grep -n 'image:' /home/jarvis/docker/music-assistant/hearth-compose.yml
   ```

   The compose file currently uses `ghcr.io/music-assistant/server:latest`; if the line is different, adjust the edit.

3. Swap the image line (only the Music Assistant service, data volume and ports stay as they are):

   ```bash
   sed -i 's|image: ghcr.io/music-assistant/server:latest|image: ytmusic-free:2.11.0|' \
     /home/jarvis/docker/music-assistant/hearth-compose.yml
   cd /home/jarvis/docker/music-assistant
   docker compose -f hearth-compose.yml config >/dev/null
   docker compose -f hearth-compose.yml up -d --force-recreate music-assistant
   ```

4. Check startup and add the provider in the Music Assistant UI:

   ```bash
   docker logs --tail 100 music-assistant | grep -iE 'ytmusic|provider|error'
   ```

   In Music Assistant: **Settings → Providers → Add Provider → YT Music Free**. There are no required fields; click Add. Existing data under `/home/jarvis/docker/music-assistant/data` is preserved.

5. Optional quick smoke test: search for a song, play it, and open a track's lyrics. Log lines containing `ytmusic_free` / `Lyrics for` show stream lookups and lyric sources.

### Rollback

```bash
cp /home/jarvis/docker/music-assistant/hearth-compose.yml.bak-20261218 \
   /home/jarvis/docker/music-assistant/hearth-compose.yml
cd /home/jarvis/docker/music-assistant
docker compose -f hearth-compose.yml up -d --force-recreate music-assistant
```

### Rebuild from source (if needed)

On DELL (or any Docker host), from the fork root:

```bash
git clone -b ytmusic-free https://github.com/GoboVR/music-assistant-server.git
cd music-assistant-server
docker build -f docker/ytmusic_free/Dockerfile -t ytmusic-free:2.11.0 .
```

Pass `--build-arg YTDLP_VERSION=2026.12.12` to pin the bundled yt-dlp release instead of latest.

## Risks and caveats

- **Pinned to Music Assistant 2.11.0.** The Dockerfile overlays three 2.11.0 core files and copies Deno from the base image's venv. Do not change `MA_BASE_IMAGE` to a newer Music Assistant tag without rebasing the fork and rebuilding; otherwise the overlay may not match or fail.
- **YouTube changes and rate limits.** Anonymous playback depends on yt-dlp, Deno and YouTube's current behaviour. Weekday self-update helps with yt-dlp changes; if YouTube blocks the home IP, playback fails until the block clears. Cached resolved URLs can be stale if YouTube invalidates them early.
- **Lyrics endpoints are public third-party services.** LRCLIB and SimpMusic were verified live; YouTube Music lyrics and Better Lyrics are best-effort and may change or be unavailable. Obscure tracks may have no lyrics.
- **Anonymous audio is ~128 kbps.** Higher-bitrate Premium streams need an account and are intentionally not used.
- **Image download at build time:** the Dockerfile fetches the latest yt-dlp release unless `YTDLP_VERSION` is set; runtime weekly updates fetch new releases too. This is intended for self-updating playback, but pin the version if you want reproducible builds.
- **Service scope:** only public YouTube/YouTube Music data; no personal library, likes, uploads, history, private playlists, podcasts or audiobooks. No Spotify or other platforms.
- **No secrets** are stored in the repo, image or compose example. The throwaway test container on DELL used test credentials only; it was stopped and its test data removed after testing.

## Files changed

- `music_assistant/providers/ytmusic_free/` — provider code, `manifest.json`, `strings.json`, icons, `README.md`.
- `music_assistant/constants.py`, `music_assistant/helpers/uri.py`, `music_assistant/controllers/music/controller.py` — pasted-link / album-ID support.
- `docker/ytmusic_free/Dockerfile`, `docker/ytmusic_free/docker-compose.example.yml`.
- `MORNING_REPORT.md` — this report.
