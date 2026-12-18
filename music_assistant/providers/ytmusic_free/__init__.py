"""YT Music Free provider for Music Assistant.

Anonymous YouTube Music streaming (search, artists, albums, public playlists,
radio/endless mix and lyrics) with no account, cookie or separate PO token server.
Audio streams are resolved with yt-dlp and Deno.
"""

from __future__ import annotations

import asyncio
import gettext
import time
from collections import Counter
from functools import lru_cache
from pathlib import Path
from typing import TYPE_CHECKING, Any
from urllib.parse import parse_qs, unquote, urlparse

import ytmusicapi
from music_assistant_models.config_entries import ConfigEntry, ConfigValueOption
from music_assistant_models.enums import (
    AlbumType,
    ConfigEntryType,
    ContentType,
    ImageType,
    MediaType,
    ProviderFeature,
    StreamType,
)
from music_assistant_models.errors import InvalidDataError, MediaNotFoundError
from music_assistant_models.media_items import (
    Album,
    Artist,
    AudioFormat,
    ItemMapping,
    MediaItemImage,
    MediaItemType,
    Playlist,
    ProviderMapping,
    SearchResults,
    Track,
    UniqueList,
)
from music_assistant_models.streamdetails import StreamDetails
from ytmusicapi.constants import SUPPORTED_LANGUAGES

from music_assistant.controllers.cache import use_cache
from music_assistant.controllers.music.constants import CACHE_CATEGORY_SEARCH_RESULTS
from music_assistant.helpers.util import infer_album_type, parse_title_and_version
from music_assistant.models.music_provider import MusicProvider

from . import helpers as ytm
from .lyrics import LyricsCache, LyricsService
from .ytdlp import YTDLPManager

if TYPE_CHECKING:
    from music_assistant_models.config_entries import ProviderConfig
    from music_assistant_models.provider import ProviderManifest

    from music_assistant import MusicAssistant
    from music_assistant.models import ProviderInstanceType

CONF_LYRICS_ENABLED = "lyrics_enabled"
CONF_AUTO_UPDATE_YTDLP = "auto_update_ytdlp"
CONF_STREAM_QUALITY = "stream_quality"
STREAM_QUALITY_BEST = "best"
STREAM_QUALITY_M4A = "m4a"
DEFAULT_STREAM_URL_EXPIRATION = 3600

YTM_DOMAIN = "https://music.youtube.com"
VARIOUS_ARTISTS_YTM_ID = "UCUTXlgdcKU5vfzFqHOWIvkA"

SUPPORTED_FEATURES = {
    ProviderFeature.SEARCH,
    ProviderFeature.ARTIST_ALBUMS,
    ProviderFeature.ARTIST_TOPTRACKS,
    ProviderFeature.SIMILAR_TRACKS,
    ProviderFeature.SIMILAR_ARTISTS,
    ProviderFeature.LYRICS,
}


def _artist_is_resolvable(artist_obj: dict[str, Any]) -> bool:
    """Return True when an artist object has an id or is the Various Artists placeholder."""
    return bool(
        artist_obj.get("id")
        or artist_obj.get("channelId")
        or artist_obj.get("name") == "Various Artists"
    )


async def setup(
    mass: MusicAssistant, manifest: ProviderManifest, config: ProviderConfig
) -> ProviderInstanceType:
    """Initialize the provider instance."""
    return YtMusicFreeProvider(mass, manifest, config, SUPPORTED_FEATURES)


class YtMusicFreeProvider(MusicProvider):
    """Anonymous YouTube Music provider with lyrics."""

    _update_task: asyncio.Task[None] | None = None
    language: str = "en"

    @property
    def max_concurrent_streams(self) -> int:
        """Limit parallel stream lookups so YouTube is not hammered."""
        return 2

    async def get_config_entries(self) -> tuple[ConfigEntry, ...]:
        """Return optional settings (no account fields are required)."""
        return (
            ConfigEntry(
                key=CONF_LYRICS_ENABLED,
                type=ConfigEntryType.BOOLEAN,
                default_value=True,
            ),
            ConfigEntry(
                key=CONF_STREAM_QUALITY,
                type=ConfigEntryType.STRING,
                options=[
                    ConfigValueOption("Best available audio", STREAM_QUALITY_BEST),
                    ConfigValueOption("Prefer M4A/AAC", STREAM_QUALITY_M4A),
                ],
                default_value=STREAM_QUALITY_BEST,
                advanced=True,
            ),
            ConfigEntry(
                key=CONF_AUTO_UPDATE_YTDLP,
                type=ConfigEntryType.BOOLEAN,
                default_value=True,
                advanced=True,
            ),
        )

    async def handle_async_init(self) -> None:
        """Prepare binaries, caches and language without needing any account."""
        mass_locale = str(getattr(self.mass.metadata, "locale", "en") or "en")
        locale_base = mass_locale.replace("-", "_").split("_")[0]
        self.language = "en"
        for lang_code in SUPPORTED_LANGUAGES:
            if lang_code in (mass_locale, locale_base):
                self.language = lang_code
                break
        self._lyrics_enabled = bool(self.config.get_value(CONF_LYRICS_ENABLED))
        self._auto_update = bool(self.config.get_value(CONF_AUTO_UPDATE_YTDLP))
        storage_dir = Path(self.mass.storage_path) / "ytmusic_free"
        self._lyrics_cache = LyricsCache(storage_dir)
        await self._lyrics_cache.load()
        self._lyrics_service = LyricsService(
            self.mass.http_session, self._lyrics_cache, self.logger
        )
        self._ytdlp = YTDLPManager(storage_dir, self.logger)
        await self._ytdlp.setup()
        if self._auto_update:
            self._update_task = asyncio.create_task(self._update_loop())

    async def unload(self, is_removed: bool = False) -> None:
        """Cancel background update task when the provider unloads."""
        if self._update_task and not self._update_task.done():
            self._update_task.cancel()
            try:
                await self._update_task
            except asyncio.CancelledError:
                pass

    @use_cache(3600 * 24, category=CACHE_CATEGORY_SEARCH_RESULTS)
    async def search(
        self, search_query: str, media_types: list[MediaType], limit: int = 5
    ) -> SearchResults:
        """Search YouTube Music anonymously for tracks, albums, artists and playlists."""
        parsed_results = SearchResults()
        ytm_filter: ytm.YTMSearchFilter | None = None
        if len(media_types) == 1:
            if media_types[0] == MediaType.ARTIST:
                ytm_filter = "artists"
            elif media_types[0] == MediaType.ALBUM:
                ytm_filter = "albums"
            elif media_types[0] == MediaType.TRACK:
                ytm_filter = "songs"
            elif media_types[0] == MediaType.PLAYLIST:
                ytm_filter = "playlists"
            elif media_types[0] == MediaType.RADIO:
                return parsed_results

        results = await ytm.search(
            query=search_query, ytm_filter=ytm_filter, limit=limit, language=self.language
        )
        items: list[MediaItemType] = []
        for result in results:
            try:
                if item := self._parse_search_result(result, media_types):
                    items.append(item)
            except InvalidDataError:
                continue
        await asyncio.gather(
            *(self._apply_artwork(item) for item in items if not item.metadata.images),
            return_exceptions=True,
        )
        artists: list[Artist] = []
        albums: list[Album] = []
        playlists: list[Playlist] = []
        tracks: list[Track] = []
        for item in items:
            if isinstance(item, Artist):
                artists.append(item)
            elif isinstance(item, Album):
                albums.append(item)
            elif isinstance(item, Playlist):
                playlists.append(item)
            elif isinstance(item, Track):
                tracks.append(item)
        parsed_results.artists = artists[:limit]
        parsed_results.albums = albums[:limit]
        parsed_results.playlists = playlists[:limit]
        parsed_results.tracks = tracks[:limit]
        return parsed_results

    @use_cache(3600 * 24 * 7)
    async def get_album(self, prov_album_id: str) -> Album:
        """Get full album details by id or URL."""
        album_id = self._normalize_id(prov_album_id)
        album_obj = await self._get_album_obj(album_id)
        album = self._parse_album(album_obj, album_id)
        await self._apply_artwork(album)
        return album

    @use_cache(3600 * 24 * 7, allow_expired_cache=True)
    async def get_album_tracks(self, prov_album_id: str) -> list[Track]:
        """Get the track list of an album."""
        album_id = self._normalize_id(prov_album_id)
        album_obj = await self._get_album_obj(album_id)
        tracks: list[Track] = []
        for track_number, track_obj in enumerate(album_obj.get("tracks") or [], 1):
            try:
                tracks.append(self._parse_track(track_obj, track_number=track_number))
            except InvalidDataError:
                continue
        return tracks

    @use_cache(3600 * 24 * 7)
    async def get_artist(self, prov_artist_id: str) -> Artist:
        """Get full artist details by id or URL."""
        artist_id = self._normalize_id(prov_artist_id)
        artist_obj = await self._get_artist_obj(artist_id)
        artist = self._parse_artist(artist_obj)
        await self._apply_artwork(artist)
        return artist

    @use_cache(3600 * 24 * 7, allow_expired_cache=True)
    async def get_artist_albums(self, prov_artist_id: str) -> list[Album]:
        """Get albums, singles and shows for an artist."""
        artist_id = self._normalize_id(prov_artist_id)
        artist_obj = await self._get_artist_obj(artist_id)
        sections = [
            (key, section)
            for key in ("albums", "singles", "shows")
            if (section := artist_obj.get(key))
        ]
        to_hydrate = [
            (key, section)
            for key, section in sections
            if section.get("browseId") and section.get("params")
        ]
        hydrated = await asyncio.gather(
            *(
                ytm.get_artist_albums(
                    channel_id=str(section["browseId"]),
                    params=str(section["params"]),
                    language=self.language,
                )
                for _key, section in to_hydrate
            ),
            return_exceptions=True,
        )
        hydrated_by_key = dict(
            zip((key for key, _section in to_hydrate), hydrated, strict=True)
        )
        seen: set[str] = set()
        albums: list[Album] = []
        for key, section in sections:
            result = hydrated_by_key.get(key)
            if isinstance(result, BaseException):
                self.logger.debug(
                    "Could not hydrate artist %s section %s: %s (using inline items)",
                    artist_obj.get("name", artist_id),
                    key,
                    result,
                )
                items = section.get("results", [])
            else:
                items = result if result is not None else section.get("results", [])
            for album_obj in items:
                browse_id = album_obj.get("browseId") or album_obj.get("id")
                if not browse_id or browse_id in seen:
                    continue
                seen.add(browse_id)
                if not album_obj.get("artists"):
                    album_obj["artists"] = [
                        {"id": artist_obj.get("channelId", artist_id), "name": artist_obj.get("name", "")}
                    ]
                try:
                    albums.append(self._parse_album(album_obj, str(browse_id)))
                except InvalidDataError:
                    continue
        return albums

    @use_cache(3600 * 24 * 7, allow_expired_cache=True)
    async def get_artist_toptracks(self, prov_artist_id: str) -> list[Track]:
        """Get up to 25 popular tracks for an artist."""
        artist_id = self._normalize_id(prov_artist_id)
        artist_obj = await self._get_artist_obj(artist_id)
        songs = artist_obj.get("songs") or {}
        if isinstance(songs, dict) and songs.get("browseId"):
            try:
                tracks = await self.get_playlist_tracks(str(songs["browseId"]))
                if tracks:
                    return tracks[:25]
            except Exception as err:  # noqa: BLE001 - fall back to search
                self.logger.debug("Artist top tracks playlist failed for %s: %s", artist_id, err)
        artist_name = str(artist_obj.get("name") or "")
        results = await ytm.search(
            query=f"{artist_name} top songs", ytm_filter="songs", limit=25, language=self.language
        )
        tracks = []
        for result in results:
            try:
                tracks.append(self._parse_track(result))
            except InvalidDataError:
                continue
        return tracks[:25]

    @use_cache(3600 * 24 * 7)
    async def get_playlist(self, prov_playlist_id: str) -> Playlist:
        """Get public playlist details by id or URL."""
        playlist_id = self._normalize_id(prov_playlist_id)
        playlist_obj = await ytm.get_playlist(
            playlist_id, language=self.language, limit=None
        )
        playlist = self._parse_playlist(playlist_obj)
        await self._apply_artwork(playlist)
        return playlist

    @use_cache(3600 * 3, allow_expired_cache=True)
    async def get_playlist_tracks(self, prov_playlist_id: str, page: int = 0) -> list[Track]:
        """Return all tracks of a public playlist."""
        if page > 0:
            return []
        playlist_id = self._normalize_id(prov_playlist_id)
        playlist_obj = await ytm.get_playlist(
            playlist_id, language=self.language, limit=None
        )
        result: list[Track] = []
        for index, track_obj in enumerate(playlist_obj.get("tracks") or [], 1):
            if not track_obj.get("isAvailable", True):
                continue
            try:
                track = self._parse_track(track_obj)
            except InvalidDataError:
                video_id = track_obj.get("videoId")
                if not video_id:
                    continue
                try:
                    track = await self.get_track(str(video_id))
                except (MediaNotFoundError, InvalidDataError):
                    continue
            track.position = index
            result.append(track)
        return result

    @use_cache(3600 * 6, allow_expired_cache=True)
    async def get_track(self, prov_track_id: str) -> Track:
        """Get full track details and attach lyrics when enabled."""
        video_id = self._normalize_id(prov_track_id)
        track_obj = await ytm.get_track(video_id, language=self.language)
        if not track_obj:
            msg = f"Track {video_id} not found on YouTube Music"
            raise MediaNotFoundError(msg)
        track = self._parse_track(track_obj)
        await self._apply_artwork(track)
        if self._lyrics_enabled:
            try:
                await self._fetch_lyrics(track, video_id)
            except asyncio.CancelledError:
                raise
            except Exception as err:  # noqa: BLE001 - lyrics must never block playback
                self.logger.warning("Lyrics lookup failed for %s: %s", track.name, err)
        return track

    @use_cache(3600 * 24, allow_expired_cache=True)
    async def get_similar_tracks(self, prov_track_id: str, limit: int = 25) -> list[Track]:
        """Get radio / endless mix tracks based on a track (anonymous watch playlist)."""
        video_id = self._normalize_id(prov_track_id)
        result = await ytm.get_song_radio_tracks(
            prov_item_id=video_id, limit=limit, language=self.language
        )
        tracks: list[Track] = []
        for track_obj in result.get("tracks") or []:
            try:
                track = self._parse_track(track_obj)
            except InvalidDataError:
                continue
            tracks.append(track)
            if len(tracks) >= limit:
                break
        return tracks

    @use_cache(3600 * 24 * 7, allow_expired_cache=True)
    async def get_similar_artists(self, prov_artist_id: str, limit: int = 25) -> list[Artist]:
        """Get related artists from the artist page when YouTube provides them."""
        artist_id = self._normalize_id(prov_artist_id)
        artist_obj = await self._get_artist_obj(artist_id)
        artists: list[Artist] = []
        for related in (artist_obj.get("related") or {}).get("results", []):
            browse_id = related.get("browseId")
            if not browse_id:
                continue
            fake = {
                "channelId": browse_id,
                "name": related.get("title", ""),
                "thumbnails": related.get("thumbnails", []),
            }
            try:
                artists.append(self._parse_artist(fake))
            except InvalidDataError:
                continue
            if len(artists) >= limit:
                break
        return artists

    async def get_stream_details(self, item_id: str, media_type: MediaType) -> StreamDetails:
        """Resolve a playable audio stream URL through yt-dlp and Deno."""
        video_id = self._normalize_id(item_id)
        quality = str(self.config.get_value(CONF_STREAM_QUALITY) or STREAM_QUALITY_BEST)
        stream = await self._ytdlp.resolve(video_id, quality)
        url = str(stream["url"])
        expiration = DEFAULT_STREAM_URL_EXPIRATION
        if parsed := parse_qs(urlparse(url).query):
            if expire_ts := parsed.get("expire", [None])[0]:
                try:
                    expiration = max(60, int(expire_ts) - int(time.time()))
                except ValueError:
                    pass
        audio_format = AudioFormat(
            content_type=self._content_type_for_ext(str(stream.get("ext") or "m4a"))
        )
        if channels := stream.get("audio_channels"):
            try:
                audio_format.channels = int(channels)
            except (TypeError, ValueError):
                pass
        if asr := stream.get("asr"):
            try:
                audio_format.sample_rate = int(asr)
            except (TypeError, ValueError):
                pass
        if abr := stream.get("abr"):
            try:
                audio_format.bit_rate = int(round(float(abr)))
            except (TypeError, ValueError):
                pass
        return StreamDetails(
            provider=self.instance_id,
            item_id=video_id,
            media_type=media_type,
            audio_format=audio_format,
            stream_type=StreamType.HTTP,
            path=url,
            can_seek=True,
            allow_seek=True,
            expiration=expiration,
            # YouTube throttles delivery to about playback rate, so treat it as realtime.
            is_realtime=True,
        )

    async def _get_album_obj(self, album_id: str) -> dict[str, Any]:
        try:
            return await ytm.get_album(album_id, language=self.language)
        except MediaNotFoundError:
            # An album shared as a playlist URL (OLAK5uy_...) is not an MPREb_ id.
            if not album_id.startswith(("OLAK5uy_", "PL")):
                raise
            playlist_obj = await ytm.get_playlist(
                album_id, language=self.language, limit=None
            )
            return {
                "id": album_id,
                "title": playlist_obj.get("title", ""),
                "thumbnails": playlist_obj.get("thumbnails", []),
                "year": playlist_obj.get("year"),
                "audioPlaylistId": album_id,
                "tracks": playlist_obj.get("tracks", []),
                "type": "Album",
            }

    async def _get_artist_obj(self, artist_id: str) -> dict[str, Any]:
        return await ytm.get_artist(artist_id, language=self.language)

    async def _fetch_lyrics(self, track: Track, video_id: str) -> None:
        title = f"{track.name} {track.version}".strip() if track.version else track.name
        artist = track.artists[0].name if track.artists else ""
        album = track.album.name if track.album else ""
        result = await self._lyrics_service.get_lyrics(
            video_id=video_id,
            title=title,
            artist=artist,
            album=album,
            duration=track.duration or 0,
        )
        if result:
            track.metadata.lyrics = result.plain
            track.metadata.lrc_lyrics = result.lrc

    async def _apply_artwork(self, item: MediaItemType) -> None:
        if item.metadata.images:
            return
        if isinstance(item, Album):
            entity = "album"
            artist = item.artists[0].name if item.artists else ""
            url = await ytm.find_itunes_artwork(
                self.mass.http_session, item.name, artist, album=item.name, entity=entity
            )
        elif isinstance(item, Track):
            artist = item.artists[0].name if item.artists else ""
            album = item.album.name if item.album else ""
            url = await ytm.find_itunes_artwork(
                self.mass.http_session, item.name, artist, album=album, entity="song"
            )
        else:
            return
        if url:
            item.metadata.images = UniqueList(
                [
                    MediaItemImage(
                        type=ImageType.THUMB,
                        path=url,
                        provider=self.instance_id,
                        remotely_accessible=True,
                    )
                ]
            )

    def _parse_search_result(
        self, result: dict[str, Any], media_types: list[MediaType]
    ) -> MediaItemType | None:
        result_type = result.get("resultType")
        if result_type == "artist" and MediaType.ARTIST in media_types:
            return self._parse_artist(result)
        if result_type == "album" and MediaType.ALBUM in media_types:
            return self._parse_album(result)
        if result_type == "playlist" and MediaType.PLAYLIST in media_types:
            return self._parse_playlist(result)
        if result_type in ("song", "video") and MediaType.TRACK in media_types:
            return self._parse_track(result)
        return None

    def _parse_album(self, album_obj: dict[str, Any], album_id: str | None = None) -> Album:
        resolved_id = album_id or album_obj.get("id") or album_obj.get("browseId")
        if not resolved_id:
            msg = "Album ID is required but not found"
            raise InvalidDataError(msg)
        title = str(album_obj.get("title") or album_obj.get("name") or "")
        name, version = parse_title_and_version(title)
        playlist_id = album_obj.get("audioPlaylistId")
        album = Album(
            item_id=str(resolved_id),
            name=name,
            version=version,
            provider=self.instance_id,
            provider_mappings={
                ProviderMapping(
                    item_id=str(resolved_id),
                    provider_domain=self.domain,
                    provider_instance=self.instance_id,
                    available=bool(album_obj.get("isAvailable", True)),
                    url=(
                        f"{YTM_DOMAIN}/playlist?list={playlist_id}"
                        if playlist_id
                        else f"{YTM_DOMAIN}/browse/{resolved_id}"
                    ),
                )
            },
        )
        if (year := album_obj.get("year")) and str(year).isdigit():
            album.year = int(year)
        if album_obj.get("thumbnails"):
            album.metadata.images = self._parse_thumbnails(album_obj["thumbnails"])
        if description := album_obj.get("description"):
            album.metadata.description = unquote(str(description))
        if "isExplicit" in album_obj:
            album.metadata.explicit = bool(album_obj["isExplicit"])
        if album_artists := album_obj.get("artists"):
            mapped_artists = [
                self._get_artist_item_mapping(artist)
                for artist in album_artists
                if _artist_is_resolvable(artist)
            ]
            if mapped_artists:
                album.artists = UniqueList(mapped_artists)
        if album_type := album_obj.get("type"):
            album.album_type = _album_type_labels(self.language).get(
                str(album_type).casefold(), AlbumType.UNKNOWN
            )
        inferred_type = infer_album_type(name, version)
        if inferred_type in (AlbumType.SOUNDTRACK, AlbumType.LIVE):
            album.album_type = inferred_type
        return album

    def _parse_artist(self, artist_obj: dict[str, Any]) -> Artist:
        artist_name = str(artist_obj.get("name") or artist_obj.get("title") or "")
        artist_id = (
            artist_obj.get("channelId")
            or artist_obj.get("id")
            or (VARIOUS_ARTISTS_YTM_ID if artist_name == "Various Artists" else None)
        )
        if not artist_id:
            msg = "Artist does not have a valid ID"
            raise InvalidDataError(msg)
        artist = Artist(
            item_id=str(artist_id),
            name=artist_name,
            provider=self.instance_id,
            provider_mappings={
                ProviderMapping(
                    item_id=str(artist_id),
                    provider_domain=self.domain,
                    provider_instance=self.instance_id,
                    url=f"{YTM_DOMAIN}/channel/{artist_id}",
                )
            },
        )
        if description := artist_obj.get("description"):
            artist.metadata.description = str(description)
        if artist_obj.get("thumbnails"):
            artist.metadata.images = self._parse_thumbnails(artist_obj["thumbnails"])
        return artist

    def _parse_playlist(self, playlist_obj: dict[str, Any]) -> Playlist:
        raw_id = str(playlist_obj.get("id") or playlist_obj.get("playlistId") or "")
        if not raw_id:
            msg = "Playlist ID is required but not found"
            raise InvalidDataError(msg)
        playlist = Playlist(
            item_id=raw_id,
            provider=self.instance_id,
            name=str(playlist_obj.get("title") or ""),
            provider_mappings={
                ProviderMapping(
                    item_id=raw_id,
                    provider_domain=self.domain,
                    provider_instance=self.instance_id,
                    url=f"{YTM_DOMAIN}/playlist?list={raw_id}",
                )
            },
            is_editable=False,
        )
        if description := playlist_obj.get("description"):
            playlist.metadata.description = str(description)
        if playlist_obj.get("thumbnails"):
            playlist.metadata.images = self._parse_thumbnails(playlist_obj["thumbnails"])
        authors = playlist_obj.get("author")
        if isinstance(authors, str):
            playlist.owner = authors
        elif isinstance(authors, list) and authors:
            playlist.owner = str(authors[0].get("name", self.name))
        elif isinstance(authors, dict):
            playlist.owner = str(authors.get("name", self.name))
        else:
            playlist.owner = self.name
        return playlist

    def _parse_track(self, track_obj: dict[str, Any], track_number: int = 0) -> Track:
        video_id = track_obj.get("videoId")
        if not video_id:
            msg = "Track is missing videoId"
            raise InvalidDataError(msg)
        title = str(track_obj.get("title") or track_obj.get("name") or "")
        if not title:
            msg = "Track is missing title"
            raise InvalidDataError(msg)
        track_id = str(video_id)
        name, version = parse_title_and_version(title)
        track = Track(
            item_id=track_id,
            provider=self.instance_id,
            name=name,
            version=version,
            provider_mappings={
                ProviderMapping(
                    item_id=track_id,
                    provider_domain=self.domain,
                    provider_instance=self.instance_id,
                    available=bool(track_obj.get("isAvailable", True)),
                    url=f"{YTM_DOMAIN}/watch?v={track_id}",
                    audio_format=AudioFormat(content_type=ContentType.M4A),
                )
            },
            disc_number=1,
            track_number=int(track_obj.get("trackNumber") or track_number or 0),
        )
        artists = [
            self._get_artist_item_mapping(artist)
            for artist in track_obj.get("artists") or []
            if isinstance(artist, dict) and _artist_is_resolvable(artist)
        ]
        if not artists:
            msg = "Track is missing artists"
            raise InvalidDataError(msg)
        track.artists = UniqueList(artists)
        if track_obj.get("thumbnails"):
            track.metadata.images = self._parse_thumbnails(track_obj["thumbnails"])
        album = track_obj.get("album")
        if isinstance(album, dict) and album.get("id"):
            track.album = self._get_item_mapping(
                MediaType.ALBUM, str(album["id"]), str(album.get("name") or "")
            )
        if "isExplicit" in track_obj:
            track.metadata.explicit = bool(track_obj["isExplicit"])
        duration = ytm.parse_duration(
            track_obj.get("duration") or track_obj.get("duration_seconds")
        )
        if duration:
            track.duration = duration
        return track

    def _parse_thumbnails(self, thumbnails_obj: list[dict[str, Any]]) -> UniqueList[MediaItemImage]:
        """Parse YT thumbnails and upgrade their URL to the highest resolution."""
        result: UniqueList[MediaItemImage] = UniqueList()
        seen: set[str] = set()
        for image in sorted(thumbnails_obj, key=lambda item: item.get("width", 0), reverse=True):
            url = str(image.get("url") or "")
            if not url:
                continue
            base, sep, suffix = url.partition("=")
            if sep and suffix[:1] in ("w", "s", "h"):
                high_url = f"{base}=w1200-h1200-p"
            else:
                high_url = url
            width = int(image.get("width") or 0)
            height = int(image.get("height") or 0)
            ratio = (width / height) if width and height else 0
            image_type = (
                ImageType.LANDSCAPE
                if "maxresdefault" in url or ratio > 2.0
                else ImageType.THUMB
            )
            if high_url in seen:
                continue
            seen.add(high_url)
            result.append(
                MediaItemImage(
                    type=image_type,
                    path=high_url,
                    provider=self.instance_id,
                    remotely_accessible=True,
                )
            )
        return result

    def _get_artist_item_mapping(self, artist_obj: dict[str, Any]) -> ItemMapping:
        artist_id = (
            artist_obj.get("id")
            or artist_obj.get("channelId")
            or (VARIOUS_ARTISTS_YTM_ID if artist_obj.get("name") == "Various Artists" else None)
        )
        if not artist_id:
            msg = "Artist does not have a valid ID"
            raise InvalidDataError(msg)
        return ItemMapping(
            media_type=MediaType.ARTIST,
            item_id=str(artist_id),
            provider=self.instance_id,
            name=str(artist_obj.get("name") or artist_obj.get("title") or "Unknown Artist"),
        )

    def _get_item_mapping(self, media_type: MediaType, key: str, name: str) -> ItemMapping:
        return ItemMapping(
            media_type=media_type,
            item_id=key,
            provider=self.instance_id,
            name=name,
        )

    @staticmethod
    def _normalize_id(value: str) -> str:
        """Extract a YouTube Music id from a raw id or a public URL."""
        raw = str(value).strip()
        if not raw:
            return raw
        if raw.startswith(("http://", "https://")):
            parsed = urlparse(raw)
            query = parse_qs(parsed.query)
            if list_values := query.get("list"):
                return list_values[0]
            if video_values := query.get("v"):
                return video_values[0]
            path = parsed.path.rstrip("/")
            if path:
                return path.rsplit("/", 1)[-1]
        return raw

    async def _update_loop(self) -> None:
        """Check weekly for safe yt-dlp/Deno updates in the background."""
        try:
            await asyncio.sleep(300)
            while not self.unloading:
                await self._ytdlp.update_safely()
                await asyncio.sleep(6 * 3600)
        except asyncio.CancelledError:
            raise

    @staticmethod
    def _content_type_for_ext(ext: str) -> ContentType:
        mapping = {
            "m4a": ContentType.M4A,
            "mp4": ContentType.MP4,
            "mp4a": ContentType.MP4A,
            "webm": ContentType.OGG,
            "mka": ContentType.OGG,
        }
        return mapping.get(ext.lower(), ContentType.try_parse(ext))


@lru_cache
def _album_type_labels(language: str) -> dict[str, AlbumType]:
    """Return the (casefolded) album type labels YouTube Music uses for a language."""
    translation = gettext.translation(
        "base",
        localedir=Path(ytmusicapi.__file__).parent / "locales",
        languages=[language],
        fallback=True,
    )
    labels = {"album": AlbumType.ALBUM, "ep": AlbumType.EP, "single": AlbumType.SINGLE}
    translated = {label: translation.gettext(label).casefold() for label in labels}
    counts = Counter(translated.values())
    return labels | {text: labels[label] for label, text in translated.items() if counts[text] == 1}
