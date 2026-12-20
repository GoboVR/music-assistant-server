"""
SponsorBlock lookup and audio segment cutting for ytmusic_free.

Only the ``music_offtopic`` category is used: these are the non-music parts of
music videos (talk, skits, silence, unrelated clips).  A track with such parts
is streamed through a small ffmpeg filter graph that keeps only the music
ranges and drops everything else.
"""

from __future__ import annotations

import asyncio
import json
import logging
import time
from typing import TYPE_CHECKING, Any

from aiohttp import ClientError, ClientTimeout

if TYPE_CHECKING:
    from aiohttp import ClientSession

SPONSORBLOCK_URL = "https://sponsor.ajay.app/api/skipSegments"
SPONSORBLOCK_CATEGORIES = ("music_offtopic",)
SPONSORBLOCK_USER_AGENT = (
    "ytmusic_free/1.0 (Music Assistant provider; https://github.com/GoboVR/music-assistant-server)"
)
CACHE_TTL_SECONDS = 12 * 3600
REQUEST_TIMEOUT_SECONDS = 5
MIN_REMOVED_SECONDS = 0.2
MIN_KEPT_SECONDS = 1.0
MERGE_GAP_SECONDS = 0.05

Range = tuple[float, float]


def parse_segments(data: Any) -> list[Range]:
    """Extract valid skip ranges from a SponsorBlock API response."""
    if not isinstance(data, list):
        return []
    ranges: list[Range] = []
    for item in data:
        if not isinstance(item, dict):
            continue
        if item.get("category") not in SPONSORBLOCK_CATEGORIES:
            continue
        if item.get("actionType", "skip") != "skip":
            continue
        segment = item.get("segment")
        if not isinstance(segment, (list, tuple)) or len(segment) < 2:
            continue
        try:
            start, end = float(segment[0]), float(segment[1])
        except (TypeError, ValueError):
            continue
        if start >= 0 and end > start:
            ranges.append((start, end))
    return _merge_ranges(ranges)


def _merge_ranges(ranges: list[Range]) -> list[Range]:
    """Sort ranges and merge overlapping or nearly touching ones."""
    merged: list[Range] = []
    for start, end in sorted(ranges):
        if merged and start <= merged[-1][1] + MERGE_GAP_SECONDS:
            merged[-1] = (merged[-1][0], max(merged[-1][1], end))
        else:
            merged.append((start, end))
    return merged


def compute_kept_ranges(segments: list[Range], duration: float) -> list[Range] | None:
    """Return the ranges of the track to keep, or None when nothing is removed."""
    if duration <= 0 or not segments:
        return None
    clipped: list[Range] = []
    for raw_start, raw_end in segments:
        start = max(0.0, min(raw_start, duration))
        end = max(0.0, min(raw_end, duration))
        if end - start > 0:
            clipped.append((start, end))
    if not clipped:
        return None
    kept: list[Range] = []
    cursor = 0.0
    for start, end in _merge_ranges(clipped):
        if start > cursor:
            kept.append((cursor, start))
        cursor = max(cursor, end)
    if cursor < duration:
        kept.append((cursor, duration))
    if not kept:
        return None
    removed = duration - sum(end - start for start, end in kept)
    if removed < MIN_REMOVED_SECONDS:
        return None
    if duration - removed < MIN_KEPT_SECONDS:
        return None
    return kept


def remaining_ranges(ranges: list[Range], seek_position: float) -> tuple[float | None, list[Range]]:
    """
    Map a seek position in the trimmed timeline to original-track ranges.

    :return: The original start position and the ranges still to play, or (None, [])
        when the seek position is at or past the end of the trimmed audio.
    """
    position = max(0.0, float(seek_position or 0))
    elapsed = 0.0
    for index, (start, end) in enumerate(ranges):
        length = end - start
        if position < elapsed + length - 1e-6:
            original_start = start + max(0.0, position - elapsed)
            return original_start, [(original_start, end), *ranges[index + 1 :]]
        elapsed += length
    return None, []


def build_filter_graph(ranges: list[Range], start: float) -> str:
    """
    Build an ffmpeg filter graph that joins the kept ranges into one stream.

    The ffmpeg input is opened with ``-ss <start>``, so times in the graph are
    relative to ``start``.
    """
    parts: list[str] = []
    for index, (range_start, range_end) in enumerate(ranges):
        rel_start = max(0.0, range_start - start)
        rel_end = max(0.0, range_end - start)
        parts.append(
            f"[a{index}]atrim=start={rel_start:.3f}:end={rel_end:.3f},"
            f"asetpts=PTS-STARTPTS[s{index}]"
        )
    if len(ranges) == 1:
        rel_end = max(0.0, ranges[0][1] - start)
        return f"[0:a]atrim=start=0.000:end={rel_end:.3f},asetpts=PTS-STARTPTS[out]"
    split_labels = "".join(f"[a{index}]" for index in range(len(ranges)))
    source_labels = "".join(f"[s{index}]" for index in range(len(ranges)))
    return (
        f"[0:a]asplit={len(ranges)}{split_labels};"
        + ";".join(parts)
        + ";"
        + source_labels
        + f"concat=n={len(ranges)}:v=0:a=1[out]"
    )


class SponsorBlockService:
    """Fetch and cache SponsorBlock skip segments for a YouTube video id."""

    def __init__(self, http_session: ClientSession, logger: logging.Logger) -> None:
        """Initialize the service."""
        self.http_session = http_session
        self.logger = logger
        self._cache: dict[str, tuple[float, list[Range]]] = {}

    async def get_segments(self, video_id: str) -> list[Range]:
        """Return merged non-music ranges for a video; failures return an empty list."""
        now = time.time()
        cached = self._cache.get(video_id)
        if cached and cached[0] > now:
            return list(cached[1])
        try:
            segments = await self._fetch(video_id)
        except asyncio.CancelledError:
            raise
        except (ClientError, TimeoutError, ValueError) as err:
            self.logger.debug("SponsorBlock lookup failed for %s: %s", video_id, err)
            return []
        if segments is None:
            return []
        if len(self._cache) > 1000:
            self._cache.clear()
        self._cache[video_id] = (now + CACHE_TTL_SECONDS, segments)
        return list(segments)

    async def _fetch(self, video_id: str) -> list[Range] | None:
        params = {
            "videoID": video_id,
            "categories": json.dumps(list(SPONSORBLOCK_CATEGORIES)),
            "actionTypes": json.dumps(["skip"]),
        }
        timeout = ClientTimeout(total=REQUEST_TIMEOUT_SECONDS)
        async with self.http_session.get(
            SPONSORBLOCK_URL,
            params=params,
            headers={"User-Agent": SPONSORBLOCK_USER_AGENT},
            timeout=timeout,
        ) as response:
            if response.status == 404:
                return []
            if response.status != 200:
                self.logger.debug(
                    "SponsorBlock lookup for %s returned HTTP %s", video_id, response.status
                )
                return None
            data = await response.json(content_type=None)
        return parse_segments(data)
