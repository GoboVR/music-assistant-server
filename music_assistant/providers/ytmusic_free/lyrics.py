"""
Multi-source lyrics lookup with strict matching and an on-disk cache.

Fallback order:
1. LRCLIB (title/artist/album/duration matched, synced first)
2. SimpMusic Lyrics API (by YouTube video id, duration matched)
3. YouTube Music's own lyrics tab (anonymous)
4. Better Lyrics (TTML endpoint, no API key)
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import re
import time
import xml.etree.ElementTree as ET
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import urlencode

from aiohttp import ClientTimeout

from .helpers import get_ytm_lyrics, normalize_text, short_title

LRCLIB_URL = "https://lrclib.net/api/search"
SIMPMUSIC_URL = "https://api-lyrics.simpmusic.org/v1"
BETTER_LYRICS_URL = "https://lyrics-api.boidu.dev/getLyrics"
USER_AGENT = (
    "ytmusic_free/1.0 (Music Assistant provider; https://github.com/GoboVR/music-assistant-server)"
)

LRC_TIME = re.compile(r"\[(\d{1,3}):(\d{2}(?:\.\d{1,3})?)\]")
LRC_WORD = re.compile(r"<\d{1,3}:\d{2}(?:\.\d{1,3})?>")
LRC_OFFSET = re.compile(r"(?m)^\s*\[offset:[^\]]*\]\s*$")
MAX_LYRICS_CHARS = 20000

FOUND_TTL = 30 * 86400
NOT_FOUND_TTL = 7 * 86400


@dataclass
class LyricsResult:
    """Lyrics text in plain and synced (LRC) form."""

    plain: str | None
    lrc: str | None
    source: str


def clean_lrc(text: str | None) -> str | None:
    """Keep line-level LRC timestamps and strip word-level timing tags."""
    if not text:
        return None
    text = str(text).replace("\r\n", "\n").replace("\r", "\n")
    text = LRC_OFFSET.sub("", text)
    lines: list[str] = []
    for raw in text.splitlines():
        line = LRC_WORD.sub("", raw)
        line = re.sub(r"\{[^}\n]*\}", "", line)
        line = line.strip()
        if not line:
            continue
        if line.lower() == "synced by noob.exe":
            continue
        if LRC_TIME.sub("", line).strip().lower() == "synced by noob.exe":
            continue
        lines.append(line)
    result = "\n".join(lines).strip()
    return result[:MAX_LYRICS_CHARS] or None


def lrc_to_plain(text: str | None) -> str | None:
    """Convert LRC text to plain text without timestamps."""
    if not text:
        return None
    lines: list[str] = []
    for line in text.splitlines():
        plain = LRC_TIME.sub("", line).strip()
        if plain:
            lines.append(plain)
    result = "\n".join(lines).strip()
    return result[:MAX_LYRICS_CHARS] or None


def _clean_plain(text: str | None) -> str | None:
    if not text:
        return None
    text = re.sub(r"[\x00-\x08\x0b-\x1f]", "", str(text).replace("\r\n", "\n"))
    result = text.strip()[:MAX_LYRICS_CHARS]
    return result or None


def _tokens_match(a: str, b: str) -> bool:
    na, nb = normalize_text(a), normalize_text(b)
    if not na or not nb:
        return False
    if na == nb:
        return True
    return len(na) >= 4 and len(nb) >= 4 and (na in nb or nb in na)


def _artist_match(want: str, got: str) -> bool:
    nw, ng = normalize_text(want), normalize_text(got)
    if not nw or not ng:
        return False
    if nw == ng or nw in ng or ng in nw:
        return True
    want_parts = [p for p in re.split(r"\s*(?:,|&|and|feat\.?|ft\.?|x)\s*", nw) if len(p) > 1]
    got_parts = {p for p in re.split(r"\s*(?:,|&|and|feat\.?|ft\.?|x)\s*", ng) if len(p) > 1}
    return any(part in got_parts or part in ng for part in want_parts)


def _duration_ok(want: int, got: Any, tolerance: int = 5) -> bool:
    if not want or got is None:
        return True
    try:
        got_seconds = float(got)
    except TypeError, ValueError:
        return False
    return abs(got_seconds - want) <= tolerance


def _build_result(synced: str | None, plain: str | None, source: str) -> LyricsResult | None:
    lrc = clean_lrc(synced)
    plain_text = _clean_plain(plain) or lrc_to_plain(lrc)
    if lrc and not LRC_TIME.search(lrc):
        # synced text without timestamps is plain text
        plain_text = plain_text or _clean_plain(lrc)
        lrc = None
    if not plain_text and not lrc:
        return None
    return LyricsResult(plain=plain_text, lrc=lrc, source=source)


def _ttml_time(value: str) -> float:
    text = value.strip()
    if ":" in text:
        parts = text.split(":")
        try:
            if len(parts) == 2:
                return int(parts[0]) * 60 + float(parts[1])
            if len(parts) == 3:
                return int(parts[0]) * 3600 + int(parts[1]) * 60 + float(parts[2])
        except ValueError:
            return 0.0
    if text.endswith("ms"):
        try:
            return float(text[:-2]) / 1000
        except ValueError:
            return 0.0
    if text.endswith(("s", "m", "h")):
        unit = text[-1]
        try:
            val = float(text[:-1])
        except ValueError:
            return 0.0
        return val * {"s": 1, "m": 60, "h": 3600}[unit]
    try:
        return float(text)
    except ValueError:
        return 0.0


def parse_ttml_to_lyrics(ttml: str) -> LyricsResult | None:
    """Parse a TTML lyrics document into plain and LRC text."""
    if not ttml or len(ttml) > 512 * 1024:
        return None
    try:
        root = ET.fromstring(ttml)  # noqa: S314 - input is an XML lyrics document
    except ET.ParseError:
        return None

    def local(tag: str) -> str:
        return tag.rsplit("}", 1)[-1]

    rows: list[tuple[float, str]] = []
    for element in root.iter():
        if local(element.tag) != "p":
            continue
        begin = element.attrib.get("begin") or ""
        if not begin:
            continue
        text_parts: list[str] = []
        if element.text and element.text.strip():
            text_parts.append(element.text.strip())
        for child in element:
            if local(child.tag) != "span":
                continue
            role = child.attrib.get("role", "")
            if role in ("x-translation", "x-roman", "x-bg"):
                continue
            part = "".join(child.itertext()).strip()
            if part:
                text_parts.append(part)
        line_text = " ".join(text_parts).strip()
        if not line_text:
            continue
        rows.append((_ttml_time(begin), line_text))
    if not rows:
        return None
    rows.sort(key=lambda row: row[0])
    plain = "\n".join(text for _, text in rows)
    has_time = any(seconds > 0 for seconds, _ in rows)
    lrc = None
    if has_time:
        lrc = "\n".join(
            f"[{int(seconds // 60):02d}:{int(seconds % 60):02d}.{int((seconds % 1) * 100):02d}]"
            f"{text}"
            for seconds, text in rows
        )
    return _build_result(lrc, plain, "Better Lyrics")


class LyricsCache:
    """Small JSON cache on disk, storing hits and misses."""

    def __init__(self, storage_dir: Path) -> None:
        """Initialize cache paths (call load() before use)."""
        self._path = storage_dir / "lyrics_cache.json"
        self._lock = asyncio.Lock()
        self._entries: dict[str, dict[str, Any]] = {}

    @staticmethod
    def make_key(video_id: str, title: str, artist: str, duration: int) -> str:
        """Build a stable key for a track."""
        raw = f"{video_id}|{normalize_text(title)}|{normalize_text(artist)}|{duration}"
        return hashlib.sha1(raw.encode("utf-8")).hexdigest()

    async def load(self) -> None:
        """Load cached lyrics from disk, ignoring a corrupt file."""
        self._entries = await asyncio.to_thread(self._load_sync)

    async def get(self, key: str) -> tuple[bool, LyricsResult | None]:
        """Return (cached, result); result is None for a cached miss."""
        async with self._lock:
            entry = self._entries.get(key)
            if not entry:
                return False, None
            ttl = FOUND_TTL if entry.get("found") else NOT_FOUND_TTL
            if time.time() - float(entry.get("ts", 0)) > ttl:
                self._entries.pop(key, None)
                return False, None
            if not entry.get("found"):
                return True, None
            return True, LyricsResult(
                plain=entry.get("plain"),
                lrc=entry.get("lrc"),
                source=str(entry.get("source") or "cache"),
            )

    async def set(self, key: str, result: LyricsResult | None) -> None:
        """Store a hit or a miss and persist the cache atomically."""
        async with self._lock:
            if result is None:
                self._entries[key] = {"found": False, "ts": time.time()}
            else:
                self._entries[key] = {
                    "found": True,
                    "ts": time.time(),
                    "plain": result.plain,
                    "lrc": result.lrc,
                    "source": result.source,
                }
            if len(self._entries) > 5000:
                # drop the oldest half to keep the file small
                ordered = sorted(self._entries.items(), key=lambda item: item[1].get("ts", 0))
                self._entries = dict(ordered[len(ordered) // 2 :])
            await asyncio.to_thread(self._save_sync)

    def _load_sync(self) -> dict[str, dict[str, Any]]:
        try:
            data = json.loads(self._path.read_text(encoding="utf-8"))
            return data if isinstance(data, dict) else {}
        except OSError, ValueError:
            return {}

    def _save_sync(self) -> None:
        try:
            self._path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self._path.with_suffix(".tmp")
            tmp.write_text(json.dumps(self._entries, separators=(",", ":")), encoding="utf-8")
            tmp.replace(self._path)
        except OSError:
            pass


class LyricsService:
    """Fetch lyrics from the fallback chain and cache the result."""

    def __init__(self, session: Any, cache: LyricsCache, logger: logging.Logger) -> None:
        """Initialize the lyrics service."""
        self._session = session
        self._cache = cache
        self._logger = logger

    async def get_lyrics(
        self,
        video_id: str,
        title: str,
        artist: str,
        album: str,
        duration: int,
    ) -> LyricsResult | None:
        """Return lyrics for a track, using the disk cache when possible."""
        key = self._cache.make_key(video_id, title, artist, duration)
        cached, result = await self._cache.get(key)
        if cached:
            if result:
                self._logger.debug("Lyrics for %s served from cache (%s)", title, result.source)
            return result

        result = None
        for name, getter in (
            ("LRCLIB", self._from_lrclib),
            ("SimpMusic", self._from_simpmusic),
            ("YouTube Music", self._from_ytmusic),
            ("Better Lyrics", self._from_better_lyrics),
        ):
            try:
                result = await getter(video_id, title, artist, album, duration)
            except asyncio.CancelledError:
                raise
            except Exception as err:  # noqa: BLE001 - each source is best effort
                self._logger.debug("Lyrics source %s failed for %s: %s", name, title, err)
                result = None
            if result:
                self._logger.info(
                    "Lyrics for %s by %s found on %s (%s)",
                    title,
                    artist or "unknown artist",
                    name,
                    "synced" if result.lrc else "plain",
                )
                break
        if result is None:
            self._logger.debug("No lyrics found for %s by %s", title, artist)
        await self._cache.set(key, result)
        return result

    async def _from_lrclib(
        self, _video_id: str, title: str, artist: str, album: str, duration: int
    ) -> LyricsResult | None:
        if not title:
            return None
        queries: list[dict[str, Any]] = []
        base: dict[str, Any] = {"track_name": title}
        if artist:
            base["artist_name"] = artist
        if album:
            base["album_name"] = album
        if duration:
            base["duration"] = duration
        queries.append(base)
        short = short_title(title)
        if short and short != title:
            alt: dict[str, Any] = {"track_name": short}
            if artist:
                alt["artist_name"] = artist
            queries.append(alt)
        if not album:
            # an album title can make a search too narrow; retry without it once
            queries.append({k: v for k, v in base.items() if k != "album_name"})
        queries.append({"q": f"{artist} {short or title}".strip()})

        candidates: list[dict[str, Any]] = []
        seen_ids: set[Any] = set()
        for params in queries:
            data = await self._get_json(LRCLIB_URL, params=params)
            if isinstance(data, list):
                for item in data:
                    if not isinstance(item, dict):
                        continue
                    if not (item.get("syncedLyrics") or item.get("plainLyrics")):
                        continue
                    if not _tokens_match(title, str(item.get("trackName") or "")):
                        continue
                    if artist and not _artist_match(artist, str(item.get("artistName") or "")):
                        continue
                    if not _duration_ok(duration, item.get("duration"), tolerance=5):
                        continue
                    item_id = item.get("id")
                    if item_id in seen_ids:
                        continue
                    seen_ids.add(item_id)
                    candidates.append(item)
            if candidates:
                break
        if not candidates:
            return None
        candidates.sort(
            key=lambda item: (
                not bool(item.get("syncedLyrics")),
                abs(float(item.get("duration") or 0) - duration) if duration else 0,
                not (album and _tokens_match(album, str(item.get("albumName") or ""))),
            )
        )
        best = candidates[0]
        return _build_result(best.get("syncedLyrics"), best.get("plainLyrics"), "LRCLIB")

    async def _from_simpmusic(
        self, video_id: str, title: str, artist: str, album: str, duration: int
    ) -> LyricsResult | None:
        if not video_id:
            return None
        data = await self._get_json(
            f"{SIMPMUSIC_URL}/{video_id}",
            headers={"User-Agent": "SimpMusicLyrics/1.0", "Accept": "application/json"},
        )
        if not isinstance(data, dict) or data.get("type") != "success":
            return None
        items = data.get("data")
        if not isinstance(items, list) or not items:
            return None
        matches: list[dict[str, Any]] = []
        for item in items:
            if not isinstance(item, dict):
                continue
            item_title = str(item.get("songTitle") or "")
            item_artist = str(item.get("artistName") or "")
            if item_title and title and not _tokens_match(title, item_title):
                continue
            if item_artist and artist and not _artist_match(artist, item_artist):
                continue
            if not _duration_ok(duration, item.get("durationSeconds"), tolerance=8):
                continue
            if not (
                item.get("syncedLyrics") or item.get("richSyncLyrics") or item.get("plainLyric")
            ):
                continue
            matches.append(item)
        if not matches:
            return None
        if duration:
            matches.sort(key=lambda item: abs(int(item.get("durationSeconds") or 0) - duration))
        best = matches[0]
        lrc = best.get("syncedLyrics") or best.get("richSyncLyrics")
        plain = best.get("plainLyric") or best.get("plainLyrics")
        return _build_result(str(lrc) if lrc else None, str(plain) if plain else None, "SimpMusic")

    async def _from_ytmusic(
        self, video_id: str, title: str, artist: str, album: str, duration: int
    ) -> LyricsResult | None:
        if not video_id:
            return None
        plain, lrc = await get_ytm_lyrics(video_id, language="en")
        return _build_result(lrc, plain, "YouTube Music")

    async def _from_better_lyrics(
        self, _video_id: str, title: str, artist: str, album: str, duration: int
    ) -> LyricsResult | None:
        if not title:
            return None
        params: dict[str, Any] = {"s": title, "a": artist}
        if duration:
            params["d"] = int(duration)
        if album:
            params["al"] = album
        data = await self._get_json(
            BETTER_LYRICS_URL,
            params=params,
            headers={"Accept": "application/json"},
        )
        if not isinstance(data, dict):
            return None
        ttml = data.get("ttml") or data.get("lyrics")
        if isinstance(ttml, str) and ttml.strip():
            return parse_ttml_to_lyrics(ttml)
        lrc = data.get("syncedLyrics") or data.get("lrc")
        plain = data.get("plainLyrics") or data.get("plain")
        return _build_result(
            str(lrc) if lrc else None, str(plain) if plain else None, "Better Lyrics"
        )

    async def _get_json(
        self,
        url: str,
        params: dict[str, Any] | None = None,
        headers: dict[str, str] | None = None,
    ) -> Any:
        if params:
            url = f"{url}?{urlencode(params)}"
        request_headers = {"User-Agent": USER_AGENT, "Accept": "application/json"}
        if headers:
            request_headers.update(headers)
        async with self._session.get(
            url,
            headers=request_headers,
            timeout=ClientTimeout(total=15),
        ) as response:
            if response.status != 200:
                return None
            return await response.json(content_type=None)
