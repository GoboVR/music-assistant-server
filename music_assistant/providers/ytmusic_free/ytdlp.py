"""
yt-dlp + Deno stream resolver with safe weekly self-update.

The provider ships yt-dlp and Deno inside the custom image, but keeps a writable
copy under the Music Assistant data directory so the binaries can update without
rebuilding the container.  Updates are validated and swapped atomically, with the
previous binary kept as a ``.bak`` fallback.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import platform
import re
import shutil
import subprocess
import sys
import time
import urllib.request
import zipfile
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlparse

from music_assistant_models.errors import (
    RateLimited,
    ResourceTemporarilyUnavailable,
    UnplayableMediaError,
)

YTDLP_RELEASE_URL = "https://github.com/yt-dlp/yt-dlp/releases/latest/download/yt-dlp"
DENO_RELEASE_URL = "https://github.com/denoland/deno/releases/latest/download/deno-{target}.zip"
DENO_TARGETS = {
    "x86_64": "x86_64-unknown-linux-gnu",
    "amd64": "x86_64-unknown-linux-gnu",
    "aarch64": "aarch64-unknown-linux-gnu",
    "arm64": "aarch64-unknown-linux-gnu",
}
YTDLP_UPDATE_INTERVAL = 7 * 86400
DENO_UPDATE_INTERVAL = 30 * 86400
DOWNLOAD_USER_AGENT = "ytmusic_free-updater/1.0"
MAX_DOWNLOAD_BYTES = 150 * 1024 * 1024


class _TransientYtdlpError(Exception):
    """A stream lookup failure that may succeed on a retry."""


class _RateLimitYtdlpError(_TransientYtdlpError):
    """YouTube rate-limited or bot-checked the stream lookup."""


class _PermanentYtdlpError(Exception):
    """A video that cannot be played (private, removed, region blocked ...)."""


class YTDLPManager:
    """Resolve YouTube Music stream URLs with yt-dlp and Deno."""

    def __init__(self, storage_dir: Path, logger: logging.Logger) -> None:
        """Initialize the manager; call setup() before use."""
        self.logger = logger
        self.bin_dir = storage_dir / "bin"
        self.ytdlp_path = self.bin_dir / "yt-dlp"
        self.deno_path = self.bin_dir / "deno"
        self._ytdlp_stamp = self.bin_dir / "ytdlp_last_update"
        self._deno_stamp = self.bin_dir / "deno_last_update"
        self._ytdlp_version = "unknown"
        self._deno_version = "unknown"
        self._semaphore = asyncio.Semaphore(2)
        self._pace_lock = asyncio.Lock()
        self._last_call = 0.0
        self._url_cache: dict[str, dict[str, Any]] = {}
        self._update_lock = asyncio.Lock()

    @property
    def ytdlp_version(self) -> str:
        """Return the active yt-dlp version."""
        return self._ytdlp_version

    @property
    def deno_version(self) -> str:
        """Return the active Deno version."""
        return self._deno_version

    async def setup(self) -> None:
        """Seed the writable binaries from the image and record their versions."""
        await asyncio.to_thread(self._setup_sync)

    async def resolve(self, video_id: str, quality: str = "best") -> dict[str, Any]:
        """Return stream info for a YouTube video id, with retries and caching."""
        cached = self._url_cache.get(video_id)
        now = time.time()
        if cached and float(cached.get("_cached_until", 0)) > now:
            return {k: v for k, v in cached.items() if k != "_cached_until"}

        last_error: Exception | None = None
        async with self._semaphore:
            for attempt in range(3):
                await self._pace()
                try:
                    info = await asyncio.to_thread(self._run_ytdlp_sync, video_id, quality)
                except _PermanentYtdlpError as err:
                    self.logger.warning("Cannot play YouTube video %s: %s", video_id, err)
                    raise UnplayableMediaError(str(err)) from err
                except _RateLimitYtdlpError as err:
                    last_error = err
                    self.logger.warning(
                        "YouTube rate limit / bot check for %s (attempt %s/3): %s",
                        video_id,
                        attempt + 1,
                        err,
                    )
                    if attempt < 2:
                        await asyncio.sleep(5 * (attempt + 1))
                except _TransientYtdlpError as err:
                    last_error = err
                    self.logger.warning(
                        "Temporary yt-dlp failure for %s (attempt %s/3): %s",
                        video_id,
                        attempt + 1,
                        err,
                    )
                    if attempt < 2:
                        await asyncio.sleep(2 * (attempt + 1))
                except Exception as err:
                    self.logger.exception("Unexpected yt-dlp error for %s", video_id)
                    raise UnplayableMediaError(f"yt-dlp failed: {err}") from err
                else:
                    expires = self._cache_until(info)
                    if expires > now + 30:
                        self._url_cache[video_id] = {**info, "_cached_until": expires}
                    return info

        message = str(last_error) if last_error else "yt-dlp did not return a stream"
        if isinstance(last_error, _RateLimitYtdlpError):
            raise RateLimited(f"YouTube rate-limited the request: {message}", backoff_time=30)
        raise ResourceTemporarilyUnavailable(f"Could not resolve YouTube stream: {message}")

    async def update_safely(self, force: bool = False) -> None:
        """Run due binary updates in a worker thread; never raises."""
        async with self._update_lock:
            try:
                if await asyncio.to_thread(self._updates_due_sync, force):
                    await asyncio.to_thread(self._update_sync, force)
            except Exception as err:  # noqa: BLE001 - background maintenance is best effort
                self.logger.warning("Binary self-update failed (keeping old binaries): %s", err)

    async def _pace(self) -> None:
        """Space stream lookups so YouTube is not hammered."""
        async with self._pace_lock:
            elapsed = time.monotonic() - self._last_call
            if elapsed < 1.0:
                await asyncio.sleep(1.0 - elapsed)
            self._last_call = time.monotonic()

    def _setup_sync(self) -> None:
        self.bin_dir.mkdir(parents=True, exist_ok=True)
        self._ensure_binary_sync("ytdlp", self.ytdlp_path)
        self._ensure_binary_sync("deno", self.deno_path)
        self._ytdlp_version = self._binary_version_sync(self.ytdlp_path, "ytdlp") or "missing"
        self._deno_version = self._binary_version_sync(self.deno_path, "deno") or "missing"
        now = time.time()
        for stamp in (self._ytdlp_stamp, self._deno_stamp):
            if not stamp.exists():
                stamp.touch()
        self.logger.info(
            "ytmusic_free binaries: yt-dlp %s (%s), Deno %s (%s)",
            self._ytdlp_version,
            self.ytdlp_path,
            self._deno_version,
            self.deno_path,
        )
        del now

    def _ensure_binary_sync(self, kind: str, target: Path) -> None:
        backup = target.with_suffix(target.suffix + ".bak")
        current = self._binary_version_sync(target, kind) if target.exists() else None
        if current is None and target.exists() and backup.exists():
            if self._binary_version_sync(backup, kind):
                self.logger.warning("Restoring %s from backup %s", kind, backup)
                shutil.copy2(backup, target)
                target.chmod(0o755)
                current = self._binary_version_sync(target, kind)
        candidates = self._bundled_candidates(kind)
        if current is None:
            for candidate in candidates:
                if not candidate.exists():
                    continue
                try:
                    shutil.copy2(candidate, target)
                    target.chmod(0o755)
                    version = self._binary_version_sync(target, kind)
                    if version:
                        self.logger.info("Seeded %s %s from %s", kind, version, candidate)
                        return
                except OSError as err:
                    self.logger.warning("Could not copy %s from %s: %s", kind, candidate, err)
            if not target.exists():
                self.logger.error(
                    "No bundled %s binary found; stream playback will fail until one is installed",
                    kind,
                )
            return
        for candidate in candidates:
            if not candidate.exists() or candidate.resolve() == target.resolve():
                continue
            candidate_version = self._binary_version_sync(candidate, kind)
            if candidate_version and self._version_tuple(candidate_version) > self._version_tuple(
                current
            ):
                try:
                    shutil.copy2(target, backup)
                    shutil.copy2(candidate, target)
                    target.chmod(0o755)
                    self.logger.info(
                        "Updated %s from bundled image %s -> %s",
                        kind,
                        current,
                        candidate_version,
                    )
                    return
                except OSError as err:
                    self.logger.warning("Could not update %s from image: %s", kind, err)

    def _bundled_candidates(self, kind: str) -> list[Path]:
        env_key = "YTMUSIC_FREE_YTDLP" if kind == "ytdlp" else "YTMUSIC_FREE_DENO"
        binary = "yt-dlp" if kind == "ytdlp" else "deno"
        candidates: list[Path] = []
        if env_value := os.environ.get(env_key):
            candidates.append(Path(env_value))
        provider_dir = Path(__file__).resolve().parent
        candidates.extend(
            [
                Path("/app/ytmusic_free/bin") / binary,
                provider_dir / "bin" / binary,
                Path("/app/venv/bin") / binary,
            ]
        )
        if found := shutil.which(binary):
            candidates.append(Path(found))
        if kind == "deno":
            if found := shutil.which("deno"):
                candidates.append(Path(found))
        return candidates

    def _binary_version_sync(self, path: Path, kind: str) -> str | None:
        if not path.exists() or not os.access(path, os.X_OK):
            return None
        cmd = (
            [sys.executable, str(path), "--version"]
            if kind == "ytdlp"
            else [str(path), "--version"]
        )
        try:
            proc = subprocess.run(  # noqa: S603
                cmd, capture_output=True, text=True, timeout=30, check=False
            )
        except OSError, subprocess.TimeoutExpired:
            return None
        if proc.returncode != 0:
            return None
        line = (proc.stdout or proc.stderr).strip().splitlines()
        if not line:
            return None
        match = re.search(r"(\d{4}\.\d{2}\.\d{2}|\d+\.\d+\.\d+)", line[0])
        return match.group(1) if match else None

    @staticmethod
    def _version_tuple(version: str) -> tuple[int, ...]:
        try:
            return tuple(int(part) for part in version.split("."))
        except ValueError:
            return (0,)

    def _run_ytdlp_sync(self, video_id: str, quality: str) -> dict[str, Any]:
        ytdlp = self.ytdlp_path
        if not ytdlp.exists():
            raise _PermanentYtdlpError("yt-dlp binary is missing from the container")
        # Prefer M4A/AAC audio: its bitrate matches the best Opus stream and it is
        # more widely supported by players (and avoids some WebM URLs that 403).
        format_selector = (
            "bestaudio[ext=m4a]/bestaudio/best"
            if quality == "m4a"
            else "bestaudio[ext=m4a]/bestaudio[ext=webm]/bestaudio/best"
        )
        cmd = [
            sys.executable or "python3",
            str(ytdlp),
            "--ignore-config",
            "--no-warnings",
            "--no-playlist",
            "--socket-timeout",
            "20",
        ]
        if self.deno_path.exists():
            cmd += ["--js-runtimes", f"deno:{self.deno_path}"]
        # yt-dlp's default clients include tv_samsung, whose TVHTML5 URLs YouTube
        # rejects with HTTP 403 when fetched.  visionos returns working 128 kbps
        # M4A URLs; the fallback list adds web_embedded and tv_simply (lower
        # quality) only when visionos cannot resolve the video.
        player_clients = (
            "visionos",
            "visionos,web_embedded,tv_simply",
        )
        proc: subprocess.CompletedProcess[str] | None = None
        error_text = ""
        for index, player_client in enumerate(player_clients):
            run_cmd = [
                *cmd,
                "--extractor-args",
                f"youtube:player_client={player_client}",
                "-j",
                "-f",
                format_selector,
                "--",
                f"https://music.youtube.com/watch?v={video_id}",
            ]
            try:
                proc = subprocess.run(  # noqa: S603
                    run_cmd, capture_output=True, text=True, timeout=120, check=False
                )
            except subprocess.TimeoutExpired as err:
                raise _TransientYtdlpError("yt-dlp timed out after 120 seconds") from err
            except OSError as err:
                raise _PermanentYtdlpError(f"Could not start yt-dlp: {err}") from err
            if proc.returncode == 0:
                break
            error_text = (proc.stderr or proc.stdout or "").strip()
            # Do not retry with other clients when YouTube rate-limited us.
            if index == 0 and not self._is_rate_limit_text(error_text):
                continue
            self._raise_ytdlp_error(error_text)
        if proc is None or proc.returncode != 0:
            self._raise_ytdlp_error(error_text)
        try:
            info = json.loads(proc.stdout)
        except ValueError as err:
            raise _TransientYtdlpError("yt-dlp returned invalid JSON") from err
        url = info.get("url")
        if not isinstance(url, str) or not url:
            raise _TransientYtdlpError("yt-dlp returned no stream URL")
        return {
            "url": url,
            "ext": str(info.get("ext") or "m4a"),
            "acodec": info.get("acodec"),
            "abr": info.get("abr"),
            "asr": info.get("asr"),
            "audio_channels": info.get("audio_channels"),
            "duration": info.get("duration"),
            "title": info.get("title"),
            "uploader": info.get("uploader") or info.get("channel"),
            "http_headers": info.get("http_headers") or {},
        }

    @staticmethod
    def _is_rate_limit_text(error_text: str) -> bool:
        low = error_text.lower().replace("\u2019", "'")
        return any(
            marker in low
            for marker in (
                "http error 429",
                "too many requests",
                "rate limit",
                "rate-limit",
                "sign in to confirm",
                "not a bot",
                "confirm you're not a bot",
            )
        )

    def _raise_ytdlp_error(self, error_text: str) -> None:
        low = error_text.lower().replace("\u2019", "'")
        summary = self._last_error_line(error_text)
        if self._is_rate_limit_text(error_text):
            raise _RateLimitYtdlpError(
                f"YouTube blocked or rate-limited the request ({summary or 'bot check'})"
            )
        if any(
            marker in low
            for marker in (
                "video unavailable",
                "this video is unavailable",
                "private video",
                "not available in your country",
                "not available in your region",
                "age-restricted",
                "members-only",
                "removed by the uploader",
                "has been terminated",
                "this live event",
            )
        ):
            raise _PermanentYtdlpError(
                f"This video is not available anonymously ({summary or 'unavailable'})"
            )
        if any(
            marker in low
            for marker in (
                "timed out",
                "timeout",
                "connection",
                "network",
                "temporary failure",
                "name or service not known",
                "failed to resolve",
                "unable to download webpage",
                "http error 5",
            )
        ):
            raise _TransientYtdlpError(summary or "network error while talking to YouTube")
        raise _TransientYtdlpError(summary or "yt-dlp failed")

    @staticmethod
    def _last_error_line(error_text: str) -> str:
        lines = [line.strip() for line in error_text.splitlines() if line.strip()]
        if not lines:
            return ""
        line = lines[-1]
        line = line.removeprefix("ERROR:").strip()
        return line[:300]

    @staticmethod
    def _cache_until(info: dict[str, Any]) -> float:
        expires_at: float | None = None
        parsed = parse_qs(urlparse(str(info.get("url") or "")).query)
        if expire_values := parsed.get("expire"):
            try:
                expires_at = float(expire_values[0]) - 60
            except ValueError, IndexError:
                expires_at = None
        if expires_at is None:
            expires_at = time.time() + 30 * 60
        return min(expires_at, time.time() + 6 * 3600)

    def _updates_due_sync(self, force: bool) -> bool:
        now = time.time()
        ytdlp_due = (
            force
            or not self._ytdlp_stamp.exists()
            or (now - self._ytdlp_stamp.stat().st_mtime > YTDLP_UPDATE_INTERVAL)
        )
        deno_due = (
            force
            or not self._deno_stamp.exists()
            or (now - self._deno_stamp.stat().st_mtime > DENO_UPDATE_INTERVAL)
        )
        return ytdlp_due or deno_due

    def _update_sync(self, force: bool) -> None:
        now = time.time()
        if (
            force
            or not self._ytdlp_stamp.exists()
            or (now - self._ytdlp_stamp.stat().st_mtime > YTDLP_UPDATE_INTERVAL)
        ):
            try:
                message = self._update_ytdlp_sync()
                self._ytdlp_version = (
                    self._binary_version_sync(self.ytdlp_path, "ytdlp") or self._ytdlp_version
                )
                self._ytdlp_stamp.touch()
                self.logger.info("yt-dlp update: %s", message)
            except Exception as err:  # noqa: BLE001
                self.logger.warning(
                    "yt-dlp update failed, keeping %s: %s", self._ytdlp_version, err
                )
        if (
            force
            or not self._deno_stamp.exists()
            or (now - self._deno_stamp.stat().st_mtime > DENO_UPDATE_INTERVAL)
        ):
            try:
                message = self._update_deno_sync()
                self._deno_version = (
                    self._binary_version_sync(self.deno_path, "deno") or self._deno_version
                )
                self._deno_stamp.touch()
                self.logger.info("Deno update: %s", message)
            except Exception as err:  # noqa: BLE001
                self.logger.warning("Deno update failed, keeping %s: %s", self._deno_version, err)

    def _update_ytdlp_sync(self) -> str:
        if not self.ytdlp_path.exists():
            raise FileNotFoundError("yt-dlp is not installed")
        old_version = self._binary_version_sync(self.ytdlp_path, "ytdlp") or "unknown"
        tmp = self.bin_dir / ".yt-dlp.new"
        self._download_sync(YTDLP_RELEASE_URL, tmp)
        tmp.chmod(0o755)
        new_version = self._binary_version_sync(tmp, "ytdlp")
        if not new_version:
            tmp.unlink(missing_ok=True)
            raise RuntimeError("downloaded yt-dlp failed validation")
        if new_version == old_version:
            tmp.unlink(missing_ok=True)
            return f"already up to date ({old_version})"
        backup = self.ytdlp_path.with_suffix(".bak")
        shutil.copy2(self.ytdlp_path, backup)
        tmp.replace(self.ytdlp_path)
        if not self._binary_version_sync(self.ytdlp_path, "ytdlp"):
            shutil.copy2(backup, self.ytdlp_path)
            raise RuntimeError("new yt-dlp failed after swap; restored backup")
        return f"updated {old_version} -> {new_version}"

    def _update_deno_sync(self) -> str:
        if not self.deno_path.exists():
            raise FileNotFoundError("Deno is not installed")
        target = DENO_TARGETS.get(platform.machine().lower())
        if not target:
            return f"unsupported architecture {platform.machine()}; skipped"
        old_version = self._binary_version_sync(self.deno_path, "deno") or "unknown"
        tmp_zip = self.bin_dir / ".deno.zip"
        tmp = self.bin_dir / ".deno.new"
        try:
            self._download_sync(DENO_RELEASE_URL.format(target=target), tmp_zip)
            with (
                zipfile.ZipFile(tmp_zip) as archive,
                archive.open("deno") as src,
                open(tmp, "wb") as dst,
            ):
                shutil.copyfileobj(src, dst)
            tmp.chmod(0o755)
            new_version = self._binary_version_sync(tmp, "deno")
            if not new_version:
                raise RuntimeError("downloaded Deno failed validation")
            if new_version == old_version:
                return f"already up to date ({old_version})"
            backup = self.deno_path.with_suffix(".bak")
            shutil.copy2(self.deno_path, backup)
            tmp.replace(self.deno_path)
            if not self._binary_version_sync(self.deno_path, "deno"):
                shutil.copy2(backup, self.deno_path)
                raise RuntimeError("new Deno failed after swap; restored backup")
            return f"updated {old_version} -> {new_version}"
        finally:
            tmp_zip.unlink(missing_ok=True)
            tmp.unlink(missing_ok=True)

    @staticmethod
    def _download_sync(url: str, dest: Path) -> None:
        if not url.startswith("https://"):
            raise ValueError("only https downloads are allowed")
        request = urllib.request.Request(  # noqa: S310
            url, headers={"User-Agent": DOWNLOAD_USER_AGENT}
        )
        with (
            urllib.request.urlopen(request, timeout=60) as response,  # noqa: S310
            open(dest, "wb") as handle,
        ):
            total = 0
            while chunk := response.read(65536):
                total += len(chunk)
                if total > MAX_DOWNLOAD_BYTES:
                    raise RuntimeError("download is larger than the allowed limit")
                handle.write(chunk)
