"""Download Bilibili audio through yt-dlp with an in-memory cookie snapshot."""


from __future__ import annotations

import json
import os
import re
import sys
import threading
from collections.abc import Mapping
from io import StringIO
from pathlib import Path
from tempfile import TemporaryDirectory, mkstemp
from urllib.parse import urlsplit

import yt_dlp

from ..auth.cookies import http_cookies
from ..core.constants import AUDIO_DOWNLOAD_TIMEOUT_SECONDS, QUALITY_TO_KBPS, YTDLP_SOCKET_TIMEOUT_SECONDS
from ..core.exceptions import DownloadError
from ..core.logging import get_logger
from ..core.types import AudioDownloadResult
from ..media_io import find_ffmpeg, run_media_worker
from ..parsing.url_extractor import detect_platform, is_bilibili_domain

logger = get_logger("MediaSurf/Download")


_DIRECT_MEDIA_DOMAINS = (
    "bilivideo.com", "bilivideo.cn", "douyin.com", "iesdouyin.com",
    "xiaohongshu.com", "xhslink.com", "kuaishou.com", "weibo.com",
    "weibo.cn", "acfun.cn", "qq.com", "qpic.cn", "qlogo.cn",
)


def _direct_media_url(url: str) -> bool:
    if is_bilibili_domain(url):
        return True
    try:
        host = (urlsplit(url).hostname or "").rstrip(".")
    except ValueError:
        return False
    return any(host == domain or host.endswith("." + domain) for domain in _DIRECT_MEDIA_DOMAINS)


class DownloadCancelledError(Exception):
    """Raised from the progress hook when the caller cancelled the download."""


class YtDlpDownloader:
    """Bilibili audio downloader."""

    def __init__(
        self,
        data_dir: str | Path,
        *,
        cookies: Mapping[str, str] | None = None,
    ) -> None:
        self._data_dir = Path(data_dir)
        self._data_dir.mkdir(parents=True, exist_ok=True)
        self._cookie_snapshot: str | None = None
        self.update_cookies(cookies)

    def update_cookies(self, cookies: Mapping[str, str] | None) -> None:
        if not cookies:
            self._cookie_snapshot = None
            try:
                (self._data_dir / "cookies.txt").unlink(missing_ok=True)  # Legacy jar on logout.
            except OSError as exc:
                logger.warning(f"cookies.txt removal failed: {type(exc).__name__}")
            return
        lines = [f".bilibili.com\tTRUE\t/\tFALSE\t0\t{name}\t{value}\n"
                 for name, value in http_cookies(cookies).items() if "\t" not in value]
        self._cookie_snapshot = "# Netscape HTTP Cookie File\n" + "".join(lines) if lines else None

    def _cookiefile_for(self) -> StringIO | None:
        # yt-dlp saves its jar at close. An in-memory snapshot keeps a stale
        # download from overwriting a newer login or restoring a logged-out jar.

        snapshot = self._cookie_snapshot
        return StringIO(snapshot) if snapshot else None

    async def download_audio_async(self, video_url: str, *, output_dir=None, quality="fast"):
        """Keep yt-dlp, its FFmpeg postprocessor and all partial files in one cancellable job."""
        target = Path(output_dir or self._data_dir).resolve()
        target.mkdir(parents=True, exist_ok=True)
        with TemporaryDirectory(prefix="ytdlp-", dir=target) as work:
            request = [work, video_url, quality, self._cookie_snapshot if is_bilibili_domain(video_url) else None]
            try:
                output = await run_media_worker(
                    sys.executable, "-B", "-E", "-s", "-m", "media.downloader",
                    cwd=str(Path(__file__).resolve().parents[2]), tree=True,
                    payload=json.dumps(request).encode("ascii"), timeout=AUDIO_DOWNLOAD_TIMEOUT_SECONDS,
                    limit=8 * 1024**2, error="download_worker_failed",
                )
                metadata = json.loads(output)
                if "failure" in metadata:
                    raise DownloadError("yt-dlp failed", user_message=metadata["failure"])
                source = Path(work) / "result.mp3"
                destination = target / (Path(work).name + ".mp3")
                result = AudioDownloadResult(file_path=str(destination), **metadata)
                if destination.exists() or source.is_symlink() or not source.is_file():
                    raise DownloadError("invalid audio worker output")
                source.rename(destination)
            except TimeoutError:
                raise
            except (ValueError, TypeError, OSError) as exc:
                raise DownloadError("invalid audio worker response") from exc
        return result

    def download_audio(
        self,
        video_url: str,
        *,
        output_dir: str | Path | None = None,
        quality: str = "fast",
        cancel_event: threading.Event | None = None,
    ) -> AudioDownloadResult:
        if cancel_event is not None and cancel_event.is_set():
            raise DownloadCancelledError("download cancelled by caller")
        target = Path(output_dir) if output_dir else self._data_dir
        target.mkdir(parents=True, exist_ok=True)

        opts = {
            "format": "bestaudio[ext=m4a]/bestaudio/best",
            "postprocessors": [
                {
                    "key": "FFmpegExtractAudio",
                    "preferredcodec": "mp3",
                    "preferredquality": QUALITY_TO_KBPS.get(quality, "64"),
                }
            ],
            "noplaylist": True,
            "quiet": True,
            "no_warnings": True,
            "cachedir": False,
            "socket_timeout": YTDLP_SOCKET_TIMEOUT_SECONDS,
        }
        cookiefile = self._cookiefile_for() if is_bilibili_domain(video_url) else None
        if cookiefile is not None:
            opts["cookiefile"] = cookiefile
        if cookiefile is not None or _direct_media_url(video_url):
            opts["proxy"] = ""
            # Keep network I/O inside yt-dlp. FFmpeg HLS can inherit the proxy
            # on segment requests even when the manifest uses -http_proxy "".
            opts["hls_prefer_native"] = True
            opts["external_downloader"] = "native"
            opts["external_downloader_args"] = {"ffmpeg_i": ["-protocol_whitelist", "file,pipe"]}

        ffmpeg_path = find_ffmpeg()
        if ffmpeg_path:
            opts["ffmpeg_location"] = ffmpeg_path

        if cancel_event is not None:
            def _abort_if_cancelled(_progress: dict) -> None:
                if cancel_event.is_set():
                    raise DownloadCancelledError("download cancelled by caller")

            opts["progress_hooks"] = [_abort_if_cancelled]
            opts["postprocessor_hooks"] = [_abort_if_cancelled]

        output = None
        try:
            with TemporaryDirectory(prefix="audio-", dir=target) as work:
                opts["outtmpl"] = str(Path(work) / "audio.%(ext)s")
                while True:
                    try:
                        with yt_dlp.YoutubeDL(opts) as ydl:
                            info = ydl.extract_info(video_url, download=True) or {}
                        break
                    except yt_dlp.utils.DownloadError as exc:
                        if cancel_event is not None and cancel_event.is_set():
                            raise DownloadCancelledError("download cancelled by caller") from exc
                        if (detect_platform(video_url) == "bilibili" and "cookiefile" in opts
                                and re.search(r"-101\b|HTTP Error (?:401|403|412)\b|cookie|log(?:ged)?[ -]?in|登录",
                                              str(exc), re.I)):
                            opts.pop("cookiefile")
                            logger.warning("B站音频下载登录态不可用，切换访客重试")
                            continue
                        raise DownloadError(str(exc)) from exc

                if cancel_event is not None and cancel_event.is_set():
                    raise DownloadCancelledError("download cancelled by caller")
                audio_path = Path(work) / "audio.mp3"
                if not audio_path.is_file():
                    raise DownloadError("yt-dlp did not produce an audio file", user_message="未获得可用的音频文件")
                fd, output_name = mkstemp(prefix="audio-", suffix=".mp3", dir=target)
                output = Path(output_name)
                os.close(fd)
                result = AudioDownloadResult(
                    file_path=str(output),
                    title=str(info.get("title", "")),
                    duration=float(info.get("duration", 0) or 0),
                    cover_url=info.get("thumbnail"),
                    platform=str(info.get("extractor_key") or info.get("extractor") or "bilibili").lower(),
                    video_id=str(info.get("id", "")),
                    raw_info=dict(info),
                )
                audio_path.replace(output)
            if cancel_event is not None and cancel_event.is_set():
                raise DownloadCancelledError("download cancelled by caller")
        except BaseException:
            if output is not None:
                output.unlink(missing_ok=True)
            raise
        return result
