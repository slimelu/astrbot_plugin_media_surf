"""Composition root for the plugin.

`MediaSurfServices` wires every component together and exposes a single
object that the AstrBot Star class can poke without knowing about the
underlying details.
"""

from __future__ import annotations

from contextlib import AsyncExitStack
from pathlib import Path
from threading import RLock

from .api.client import BilibiliHTTPClient
from .auth.cookies import CookieJar, credential_key, device_cookies, http_cookies
from .auth.qrlogin import QRLoginService
from .core.config import PluginConfig
from .core.logging import get_logger
from .discussion import VideoDiscussion
from .downloader.ytdlp_downloader import YtDlpDownloader
from .transcription.bcut_provider import BCutTranscriber
from .transcription.pipeline import TranscriptPipeline
from .video_routes import VideoCache
from .visual import VideoVisualEvidence
from .xhs import XhsVideoService
from .activity import MediaActivity


class MediaSurfServices:
    """All plugin-level singletons assembled in one place.

    Construction is intentionally synchronous so the Star class can build
    services in `__init__` and tests can mount everything without an event
    loop.
    """

    def __init__(
        self,
        *,
        config: PluginConfig,
        data_dir: str,
        astrbot_context: object | None = None,
    ) -> None:
        self.logger = get_logger("MediaSurf", debug_enabled=config.debug_mode)
        self.config = config
        self._closed = False
        self.data_dir = data_dir
        self.astrbot_context = astrbot_context
        self.video_cache = VideoCache(ttl=config.rewatch_ttl_minutes * 60)
        self.media_activity = MediaActivity(data_dir)
        self.record_media = self.media_activity.record
        Path(data_dir).mkdir(parents=True, exist_ok=True)

        # Auth + cookies
        self.cookies = CookieJar(data_dir)
        self._cookie_lock = RLock()

        # Networking
        self.bili_guest = BilibiliHTTPClient()
        self.http_client = BilibiliHTTPClient(
            self._http_cookies(), prepare_account=self.prepare_account_cookies, guest=self.bili_guest,
        )
        self.qrlogin = QRLoginService(self.qr_device_cookies)

        # Download / transcription
        self.downloader = YtDlpDownloader(
            data_dir=str(Path(data_dir) / "audio"),
            cookies=self._http_cookies(),
        )
        self.transcriber = BCutTranscriber()
        self.pipeline = TranscriptPipeline(self.downloader, self.transcriber)
        self.visual = VideoVisualEvidence(self)
        self.xhs = XhsVideoService(self)
        self.discussion = VideoDiscussion(self)

    def _http_cookies(self):
        return http_cookies(self.cookies.get())

    def update_cookies(self, cookies: dict[str, str] | None) -> bool:
        with self._cookie_lock:
            if self._closed:
                return False
            saved = True
            if cookies is None:
                saved = self.cookies.clear() is not False
            else:
                known = device_cookies(cookies)
                previous = device_cookies(self.cookies.get())
                if len(known) != 2 and len(previous) == 2:
                    known = previous
                if not self.cookies.save({**cookies, **known}):
                    return False
            active = self._http_cookies()
            self.http_client.update_cookies(active)
            self.downloader.update_cookies(active)
            return saved

    def replace_bili_cookies(self, identity, cookies):
        with self._cookie_lock:
            if credential_key(self.cookies.get()) != identity:
                return False
            return self.update_cookies(cookies)

    async def qr_device_cookies(self):
        return await self.http_client.official_device(self.cookies.get())

    async def prepare_account_cookies(self, snapshot=None):
        active = self.cookies.get() if snapshot is None else snapshot
        identity = credential_key(active)
        if not identity:
            return active
        pair = await self.http_client.official_device(active)
        with self._cookie_lock:
            current = self.cookies.get()
            if credential_key(current) != identity:
                if snapshot is not None:
                    return active
                return self.http_client.with_account_fallback(current) if current.get("SESSDATA") else current
            if len(device_cookies(current)) == 2:
                return current
            current = {**current, **pair}
            if pair:
                self.update_cookies(current)
            return self.http_client.with_account_fallback(current)

    def is_logged_in(self) -> bool:
        return self.cookies.is_logged_in()

    async def shutdown(self) -> None:
        self._closed = True
        async with AsyncExitStack() as cleanup:
            for close in (self.media_activity.close, self.pipeline.close, self.bili_guest.close, self.http_client.close,
                          self.video_cache.shutdown, self.visual.close, self.xhs.close, self.discussion.close):
                cleanup.push_async_callback(close)
