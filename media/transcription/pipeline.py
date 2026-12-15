"""Acquire and validate Bilibili audio transcriptions after official subtitles fail."""


from __future__ import annotations

import asyncio
import threading
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from ..core.constants import (
    ASR_TIMEOUT_SECONDS,
    AUDIO_DOWNLOAD_TIMEOUT_SECONDS,
)
from ..core.exceptions import MediaSurfError, TranscriptionError
from ..core.logging import get_logger
from ..core.tasks import drain
from ..core.transcript_validation import validate_transcript
from ..core.types import AudioDownloadResult, TranscriptResult
from ..downloader.ytdlp_downloader import YtDlpDownloader
from .bcut_provider import BCutTranscriber

logger = get_logger("MediaSurf/Pipeline")


@dataclass(slots=True)
class PipelineOutput:
    transcript: TranscriptResult
    audio: AudioDownloadResult | None  # set when we downloaded audio for ASR


class TranscriptPipeline:
    """Coordinates yt-dlp + BCut to obtain a `TranscriptResult`."""

    def __init__(self, downloader: YtDlpDownloader, transcriber: BCutTranscriber) -> None:
        self._downloader = downloader
        self._transcriber = transcriber
        self._workers: dict[asyncio.Future, Callable] = {}
        self._closed = False

    def _start_worker(self, work, cancelled: threading.Event | None = None) -> asyncio.Future:
        if self._closed:
            raise asyncio.CancelledError
        future = (asyncio.get_running_loop().run_in_executor(None, work) if cancelled
                  else asyncio.create_task(work()))
        self._workers[future] = cancelled.set if cancelled else future.cancel
        future.add_done_callback(self._workers.pop)
        return future

    async def close(self) -> None:
        self._closed = True
        workers = tuple(self._workers.items())
        for _, cancel in workers:
            cancel()
        await drain(asyncio.gather(*(worker for worker, _ in workers), return_exceptions=True))

    async def fetch(
        self,
        video_url: str,
        *,
        quality: str = "fast",
        expected_duration: float = 0,
        output_dir: str | Path | None = None,
    ) -> PipelineOutput:
        output_options = {"output_dir": output_dir} if output_dir is not None else {}
        if isinstance(self._downloader, YtDlpDownloader):
            download = self._start_worker(
                lambda: self._downloader.download_audio_async(video_url, quality=quality, **output_options)
            )
        else:
            cancel = threading.Event()
            download = self._start_worker(
                lambda: self._downloader.download_audio(video_url, quality=quality, cancel_event=cancel, **output_options),
                cancel,
            )

        def cleanup_late_audio(done: asyncio.Future[AudioDownloadResult]) -> None:
            if not done.cancelled() and done.exception() is None:
                self.cleanup_audio(done.result())

        try:
            audio_meta = await asyncio.wait_for(
                asyncio.shield(download),
                timeout=AUDIO_DOWNLOAD_TIMEOUT_SECONDS,
            )
        except (TimeoutError, asyncio.CancelledError) as exc:
            download.add_done_callback(cleanup_late_audio)
            if stop := self._workers.get(download):
                stop()
            if isinstance(download, asyncio.Task):
                await drain(asyncio.gather(download, return_exceptions=True))
            if isinstance(exc, asyncio.CancelledError):
                raise
            raise MediaSurfError(
                f"audio download timed out after {AUDIO_DOWNLOAD_TIMEOUT_SECONDS}s",
                user_message="❌ 音频下载超时(视频较长或 B 站访问慢)",
            ) from exc

        # From here on the audio file exists on disk. Every failure path must
        # delete it, otherwise ASR timeouts/errors leak one file per attempt;
        # on success the caller owns cleanup (after the LLM step finishes).
        asr_worker = None
        try:
            if expected_duration and audio_meta.duration:
                if abs(audio_meta.duration - expected_duration) > max(5, expected_duration * 0.05):
                    raise TranscriptionError("duration mismatch", stage="audio")
            cancel_event = threading.Event()
            asr_worker = self._start_worker(
                lambda: self._transcriber.transcribe(audio_meta.file_path, cancel_event),
                cancel_event,
            )
            try:
                transcript = await asyncio.wait_for(asyncio.shield(asr_worker), timeout=ASR_TIMEOUT_SECONDS)
            except asyncio.TimeoutError:
                cancel_event.set()
                raise TranscriptionError("timed out", stage="asr") from None
            except asyncio.CancelledError:
                cancel_event.set()
                raise

            if transcript is None or not transcript.has_content:
                raise TranscriptionError("empty speech", stage="decode")
            try:
                validate_transcript(
                    transcript.full_text,
                    expected_duration or audio_meta.duration,
                    transcript.segments,
                )
            except (ValueError, TypeError) as exc:
                raise TranscriptionError("transcript outside video bounds", stage="validate") from exc
        except BaseException:
            if asr_worker is not None and not asr_worker.done():
                def cleanup_late_asr(done: asyncio.Future) -> None:
                    # Retrieve the exception if no caller is still awaiting the worker.
                    if not done.cancelled():
                        done.exception()
                    self.cleanup_audio(audio_meta)
                asr_worker.add_done_callback(cleanup_late_asr)
            else:
                if asr_worker is not None and not asr_worker.cancelled():
                    asr_worker.exception()
                self.cleanup_audio(audio_meta)
            raise

        return PipelineOutput(transcript=transcript, audio=audio_meta)

    @staticmethod
    def cleanup_audio(audio_meta: AudioDownloadResult | None) -> None:
        if not audio_meta or not audio_meta.file_path:
            return
        path = Path(audio_meta.file_path)
        try:
            path.unlink(missing_ok=True)
        except OSError as exc:
            logger.warning("audio cleanup failed: %s", type(exc).__name__)
