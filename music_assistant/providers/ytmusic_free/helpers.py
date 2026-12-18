"""
Anonymous helper wrappers around ytmusicapi and a small iTunes artwork lookup.

The YouTube Music web client works without any account.  These helpers only use
public, signed-out endpoints so the provider never asks for a login, a cookie or
a PO token.  All blocking ytmusicapi calls run in a worker thread behind a shared
throttler so a single provider instance cannot flood YouTube.
"""

from __future__ import annotations

import asyncio
import logging
import re
from collections.abc import Callable
from functools import cache
from typing import Any, Literal

import ytmusicapi
from aiohttp import ClientTimeout
from music_assistant_models.errors import (
    MediaNotFoundError,
    RateLimited,
    ResourceTemporarilyUnavailable,
)
from requests.exceptions import RequestException
from ytmusicapi.exceptions import YTMusicError, YTMusicServerError

from music_assistant.constants import MASS_LOGGER_NAME
from music_assistant.helpers.throttle_retry import ThrottlerManager, throttle_with_retries
from music_assistant.models.music_provider import ARTIST_ALBUMS_LIMIT

YTMSearchFilter = Literal["artists", "albums", "songs", "videos", "playlists"]

YTM_DOMAIN = "https://music.youtube.com"
ITUNES_SEARCH_URL = "https://itunes.apple.com/search"

_BRACKET_NOISE = re.compile(
    r"[\(\[][^)\]]*(official|video|audio|lyric|lyrics|remaster|remastered|live|hd|4k|mv|m/v|"
    r"visualizer|feat\.?|ft\.?|with)[^)\]]*[\)\]]",
    re.IGNORECASE,
)
_NON_WORD = re.compile(r"[\W_]+", re.UNICODE)


def normalize_text(text: str | None) -> str:
    """Return a lower-case, punctuation-free form used for lyrics matching."""
    cleaned = _BRACKET_NOISE.sub(" ", str(text or ""))
    return " ".join(_NON_WORD.sub(" ", cleaned.lower()).split())


def short_title(title: str | None) -> str:
    """Remove bracketed extras (feat, remaster, live ...) from a title."""
    return " ".join(_BRACKET_NOISE.sub(" ", str(title or "")).split())


def parse_duration(value: Any) -> int:
    """Parse a ytmusicapi duration (seconds or mm:ss) into whole seconds."""
    if value is None:
        return 0
    if isinstance(value, (int, float)):
        return int(value)
    text = str(value).strip()
    if not text:
        return 0
    if text.isdigit():
        return int(text)
    parts = text.split(":")
    try:
        if len(parts) == 2:
            return int(parts[0]) * 60 + int(parts[1])
        if len(parts) == 3:
            return int(parts[0]) * 3600 + int(parts[1]) * 60 + int(parts[2])
    except ValueError:
        return 0
    return 0


class _YTMusicGate:
    """Shared throttle and error translation for all anonymous ytmusicapi calls."""

    logger = logging.getLogger(f"{MASS_LOGGER_NAME}.ytmusic_free")
    # Signed-out YouTube Music is quick to flag bursts as automated traffic.
    throttler = ThrottlerManager(
        rate_limit=5,
        period=1,
        retry_attempts=3,
        initial_backoff=3,
    )

    @throttle_with_retries
    async def run_ytmusicapi(self, func: Callable[[], Any]) -> Any:
        """Run a blocking ytmusicapi call in a thread and classify failures."""
        try:
            return await asyncio.to_thread(func)
        except YTMusicServerError as err:
            message = str(err)
            if message.startswith("Server returned HTTP 429"):
                raise RateLimited(
                    "YouTube Music is rate limiting requests", backoff_time=30
                ) from err
            if message.startswith(("Server returned HTTP 400", "Server returned HTTP 404")):
                raise MediaNotFoundError("YouTube Music rejected the requested item id") from err
            if message.startswith(("Server returned HTTP 5", "Server returned HTTP 503")):
                raise ResourceTemporarilyUnavailable(
                    "YouTube Music is temporarily unavailable", backoff_time=10
                ) from err
            raise ResourceTemporarilyUnavailable(message) from err
        except (YTMusicError, RequestException, TimeoutError) as err:
            raise ResourceTemporarilyUnavailable(f"YouTube Music request failed: {err}") from err
        except (KeyError, IndexError) as err:
            raise MediaNotFoundError("YouTube Music returned an unexpected response") from err


_GATE = _YTMusicGate()


async def _run_ytmusic[T](func: Callable[[], T]) -> T:
    """Run a blocking ytmusicapi call throttled in a worker thread."""
    result: T = await _GATE.run_ytmusicapi(func)
    return result


@cache
def _client(language: str = "en") -> ytmusicapi.YTMusic:
    """Return a shared anonymous client for the given response language."""
    return ytmusicapi.YTMusic(language=language)


async def search(
    query: str,
    ytm_filter: YTMSearchFilter | None = None,
    limit: int = 20,
) -> list[dict[str, Any]]:
    """Search YouTube Music without an account and normalize result fields."""

    def _search() -> list[dict[str, Any]]:
        # Keep search in English: ytmusicapi matches the result shelf title against
        # the English filter name, which fails when YouTube translates the shelf.
        results = _client("en").search(query=query, filter=ytm_filter, limit=limit)
        for result in results:
            if result.get("resultType") == "artist":
                if result.get("artists"):
                    first = result["artists"][0]
                    result["id"] = first.get("id") or result.get("browseId")
                    result["name"] = (
                        first.get("name") or result.get("artist") or result.get("title")
                    )
                    result.pop("artists", None)
                else:
                    result["id"] = result.pop("browseId", None)
                    result["name"] = result.get("artist") or result.get("title") or ""
            elif result.get("resultType") == "playlist":
                if "playlistId" in result:
                    result["id"] = result.pop("playlistId")
                elif "browseId" in result:
                    result["id"] = result.pop("browseId")
        return results[:limit]

    return await _run_ytmusic(_search)


async def get_artist(prov_artist_id: str, language: str = "en") -> dict[str, Any]:
    """Get an artist page (top songs, albums, singles, related artists)."""

    def _get_artist() -> dict[str, Any]:
        ytm = _client(language)
        try:
            artist = ytm.get_artist(channelId=prov_artist_id)
            artist["channelId"] = prov_artist_id
            return artist
        except KeyError:
            try:
                channel = ytm.get_user(channelId=prov_artist_id)
                return {"channelId": prov_artist_id, "name": channel.get("name", "Unknown")}
            except KeyError, YTMusicError:
                return {"channelId": prov_artist_id, "name": "Unknown"}

    return await _run_ytmusic(_get_artist)


async def get_artist_albums(
    channel_id: str,
    params: str,
    language: str = "en",
) -> list[dict[str, Any]]:
    """Get a full artist album section (albums, singles or shows)."""

    def _get_artist_albums() -> list[dict[str, Any]]:
        ytm = _client(language)
        return ytm.get_artist_albums(channelId=channel_id, params=params, limit=ARTIST_ALBUMS_LIMIT)

    return await _run_ytmusic(_get_artist_albums)


async def get_album(prov_album_id: str, language: str = "en") -> dict[str, Any]:
    """Get an album with the correct album-version video ids for its tracks."""

    def _get_album() -> dict[str, Any]:
        ytm = _client(language)
        album = ytm.get_album(browseId=prov_album_id)
        playlist_id = album.get("audioPlaylistId")
        if playlist_id:
            # Album tracks can point at the original single video; the album playlist
            # points at the album version, which matches the playable audio better.
            try:
                album_playlist = ytm.get_playlist(playlistId=playlist_id, limit=None)
            except YTMusicError:
                return album
            playlist_tracks = album_playlist.get("tracks", [])
            if len(playlist_tracks) != len(album.get("tracks", [])):
                return album
            by_title = {t.get("title"): t for t in playlist_tracks}
            for album_track in album.get("tracks", []):
                if playlist_track := by_title.get(album_track.get("title")):
                    album_track["videoId"] = playlist_track.get("videoId")
                    album_track["isAvailable"] = playlist_track.get("isAvailable", True)
        return album

    return await _run_ytmusic(_get_album)


async def get_playlist(
    prov_playlist_id: str,
    language: str = "en",
    limit: int | None = None,
) -> dict[str, Any]:
    """Get a public playlist with its tracks."""

    def _get_playlist() -> dict[str, Any]:
        ytm = _client(language)
        playlist = ytm.get_playlist(playlistId=prov_playlist_id, limit=limit)
        playlist["id"] = prov_playlist_id if not playlist.get("id") else playlist["id"]
        return playlist

    return await _run_ytmusic(_get_playlist)


async def get_track(prov_track_id: str, language: str = "en") -> dict[str, Any] | None:
    """Get basic metadata for a single YouTube video id."""

    def _get_song() -> dict[str, Any] | None:
        ytm = _client(language)
        response = ytm.get_song(videoId=prov_track_id)
        video = response.get("videoDetails")
        if not video:
            return None
        track: dict[str, Any] = {
            "videoId": video.get("videoId", prov_track_id),
            "title": video.get("title", ""),
            "artists": [
                {
                    "channelId": video.get("channelId"),
                    "name": video.get("author", "Unknown Artist"),
                }
            ],
            "duration": video.get("lengthSeconds", 0),
            "isAvailable": response.get("playabilityStatus", {}).get("status") == "OK",
        }
        thumbnails: list[dict[str, Any]] = []
        microformat = response.get("microformat", {}).get("microformatDataRenderer", {})
        if microformat:
            thumbnails = list(
                microformat.get("thumbnail", {}).get("thumbnails")
                or video.get("thumbnail", {}).get("thumbnails")
                or []
            )
        if not thumbnails:
            thumbnails = list(video.get("thumbnail", {}).get("thumbnails") or [])
        if thumbnails:
            track["thumbnails"] = thumbnails
        return track

    return await _run_ytmusic(_get_song)


async def get_song_radio_tracks(
    prov_item_id: str,
    limit: int = 25,
    language: str = "en",
) -> dict[str, Any]:
    """Get the anonymous radio / endless mix for a track."""

    def _get_radio() -> dict[str, Any]:
        ytm = _client(language)
        result = ytm.get_watch_playlist(
            videoId=prov_item_id,
            playlistId=f"RDAMVM{prov_item_id}",
            limit=limit,
            radio=True,
        )
        tracks = result.get("tracks")
        if isinstance(tracks, list):
            for track in tracks:
                if track.get("thumbnail"):
                    track["thumbnails"] = track.pop("thumbnail")
                if track.get("length"):
                    track["duration"] = parse_duration(track["length"])
        return result

    return await _run_ytmusic(_get_radio)


async def get_ytm_lyrics(video_id: str, language: str = "en") -> tuple[str | None, str | None]:
    """Return (plain, lrc) lyrics from YouTube Music's own lyrics tab, if available."""

    def _get_lyrics() -> tuple[str | None, str | None]:
        ytm = _client(language)
        watch = ytm.get_watch_playlist(videoId=video_id, limit=1)
        browse_id = watch.get("lyrics")
        if not isinstance(browse_id, str) or not browse_id:
            return None, None
        timed = ytm.get_lyrics(browse_id, timestamps=True)
        plain: str | None = None
        lrc: str | None = None
        if isinstance(timed, dict):
            lines = timed.get("lyrics")
            if isinstance(lines, list):
                rows: list[tuple[int, str]] = []
                plain_lines: list[str] = []
                for line in lines:
                    if not isinstance(line, dict):
                        continue
                    text = str(line.get("text") or line.get("lyricLine") or "").strip()
                    if not text:
                        continue
                    start = line.get("start_time")
                    if start is None:
                        start = line.get("startTime") or 0
                    try:
                        start_ms = int(float(start))
                    except TypeError, ValueError:
                        start_ms = 0
                    rows.append((start_ms, text))
                    plain_lines.append(text)
                if rows:
                    plain = "\n".join(plain_lines).strip() or None
                    if any(start > 0 for start, _ in rows):
                        lrc = "\n".join(
                            f"[{(start // 60000):02d}:{((start // 1000) % 60):02d}."
                            f"{((start % 1000) // 10):02d}]{text}"
                            for start, text in rows
                        )
            elif isinstance(lines, str):
                plain = lines.strip() or None
        if not plain:
            plain_result = ytm.get_lyrics(browse_id, timestamps=False)
            if isinstance(plain_result, dict):
                plain_value = plain_result.get("lyrics")
                if isinstance(plain_value, str):
                    plain = plain_value.strip() or None
        return plain, lrc

    return await _run_ytmusic(_get_lyrics)


async def find_itunes_artwork(
    session: Any,
    title: str,
    artist: str,
    album: str = "",
    entity: str = "song",
) -> str | None:
    """Find a cover picture in the public iTunes catalog and return a 1000px URL."""
    term = " ".join(
        part for part in (artist, album if entity == "album" else title) if part
    ).strip()
    if not term:
        return None
    try:
        async with session.get(
            ITUNES_SEARCH_URL,
            params={"term": term, "media": "music", "entity": entity, "limit": 10},
            timeout=ClientTimeout(total=10),
        ) as response:
            if response.status != 200:
                return None
            data = await response.json(content_type=None)
    except Exception:  # noqa: BLE001 - cover art is optional
        return None
    want_artist = normalize_text(artist)
    want_album = normalize_text(album)
    best: tuple[int, str] | None = None
    for item in data.get("results", []) if isinstance(data, dict) else []:
        small = item.get("artworkUrl100")
        if not small:
            continue
        score = 0
        got_artist = normalize_text(item.get("artistName"))
        got_album = normalize_text(item.get("collectionName"))
        if not want_artist or want_artist in got_artist or got_artist in want_artist:
            score += 2
        if want_album and (want_album == got_album or want_album in got_album):
            score += 1
        if score == 0:
            continue
        url = str(small).replace("100x100bb", "1000x1000bb")
        if best is None or score > best[0]:
            best = (score, url)
    return best[1] if best else None
