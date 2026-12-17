"""Own one bounded Xiaohongshu download and its local speech/visual evidence."""

from __future__ import annotations

import asyncio
import math
import re
import shutil
import stat
import sys
import tempfile
import time
import uuid
from contextlib import asynccontextmanager
from copy import deepcopy
from hashlib import sha256
from pathlib import Path
from typing import Any

from .video_ack import AckSession
from .core.logging import get_logger
from .core.tasks import cancel_tasks, finish_thread
from .core.transcript_validation import validate_transcript
from .media_io import VisualReadError, download_cdn, find_ffmpeg, probe_local_video, run_ffmpeg
from .timeline import normalize_segments
from .public_http import checked_https_url
from .visual import MAX_BYTES, MAX_DURATION
from .video_routes import timed_segments
from .xhs_source import video_allowed

logger = get_logger("MediaSurf/XHS")
TOTAL_TIMEOUT = 300
DOWNLOAD_TIMEOUT = 45


def checked_media_url(value: str) -> str:
    """Accept only HTTPS Xiaohongshu CDN URLs without embedded credentials."""
    return checked_https_url(value, ("xhscdn.com",))


class XhsMediaPipeline:
    """Serialize media jobs and stop their subprocesses before deleting files."""

    def __init__(self, services: Any) -> None:
        """Create the owned temporary root and sweep only recognizable old jobs."""
        self.services = services
        data = Path(services.data_dir).resolve()
        self._root = data / "xhs_media_tmp"
        attrs = getattr(self._root.lstat(), "st_file_attributes", 0) if self._root.exists() else 0
        if self._root.is_symlink() or attrs & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0):
            raise ValueError("unsafe_media_root")
        self._root.mkdir(parents=True, exist_ok=True)
        if self._root.resolve().parent != data:
            raise ValueError("unsafe_media_root")
        self._slot = asyncio.Semaphore(1)
        self._closed = False
        self._tasks: set[asyncio.Task] = set()
        for child in self._root.iterdir():
            if re.fullmatch(r"job_[0-9a-f]{32}", child.name):
                try:
                    self._remove_job(child, startup=True)
                except OSError as exc:
                    logger.warning("Previous media directory unavailable (%s)", type(exc).__name__)

    def _remove_job(self, directory: Path, *, startup: bool = False) -> None:
        """Remove only owned descendants, refusing all links and reparse points."""
        if (
            not re.fullmatch(r"job_[0-9a-f]{32}", directory.name)
            or directory.parent != self._root
            or not directory.exists()
            or directory.resolve() != directory
            or not directory.is_dir()
            or getattr(directory.lstat(), "st_file_attributes", 0) & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0)
        ):
            return
        # A stale job can contain unrelated data. Validate the entire inventory before removing any file.
        entries = []
        for path in directory.iterdir():
            info = path.lstat()
            if getattr(info, "st_file_attributes", 0) & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0):
                return
            if stat.S_ISDIR(info.st_mode) and re.fullmatch(r"ocr_[a-z0-9_]+", path.name):
                for frame in path.iterdir():
                    if not re.fullmatch(r"frame_[0-9]{4}\.png|manifest\.json", frame.name):
                        return
                    entries.append(frame)
            elif path.name in (".owner.lock", "source.mp4"):
                entries.append(path)
            else:
                return
        for path in entries:
            info = path.lstat()
            if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or path.resolve() != path
                    or getattr(info, "st_file_attributes", 0) & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0)):
                return
        if startup:
            marker = directory / ".owner.lock"
            if marker.is_file():
                try:
                    with marker.open("r+b") as handle:
                        if sys.platform == "win32":
                            import msvcrt

                            msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
                        else:
                            import fcntl

                            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
                except OSError:
                    return
            elif time.time() - directory.stat().st_mtime <= TOTAL_TIMEOUT + 60:
                # Do not race another instance between mkdir and marker creation.
                return
        for path in entries:
            path.unlink(missing_ok=True)
        for child in directory.iterdir():
            if re.fullmatch(r"ocr_[a-z0-9_]+", child.name):
                child.rmdir()
        directory.rmdir()

    async def process(self, note: dict, umo: str = "", *, event=None, detail=False) -> dict:
        """Download once, derive speech and frames locally, then erase artifacts."""
        result = {key: note.get(key, "") for key in ("source_key", "note_id", "title", "url", "note_body")}
        result.update(
            platform="xiaohongshu",
            note_type="video",
            status="unavailable",
            basis="unavailable",
            text="",
            segments=[],
            duration=0.0,
            voice={"status": "unavailable", "reason": "not_read"},
            visual={
                "version": 2,
                "source_key": result["source_key"],
                "note_id": result["note_id"],
                "status": "unavailable",
                "frames": [],
                "text": "",
                "reason": "not_read",
            },
            timeline_version=1,
            validation_version=1,
            truncated=False,
            read_at=time.time(),
        )
        if self._closed:
            result["reason"] = "pipeline_closed"
            return result
        if not video_allowed(note, umo, self.services.config):
            result["reason"] = "public_access_unverified"
            return result
        task = asyncio.current_task()
        if task is not None:
            self._tasks.add(task)
        job = asyncio.create_task(self._process(note, umo, result, event=event, detail=detail))
        try:
            await asyncio.wait_for(asyncio.shield(job), timeout=TOTAL_TIMEOUT)
        except Exception as exc:
            reason = (
                str(exc)
                if isinstance(exc, ValueError) and re.fullmatch(r"[a-z_]+", str(exc))
                else type(exc).__name__
            )
            result.update(status="unavailable", reason=reason[:80])
        finally:
            try:
                await cancel_tasks(job)
            finally:
                self._tasks.discard(task)
        return result

    async def _process(self, note: dict, umo: str, result: dict, *, event=None, detail=False) -> None:
        """Run one owned media job under a bounded concurrency slot."""
        source_key = str(note.get("source_key") or "")
        note_id = str(note.get("note_id") or "")
        config = getattr(self.services, "config", None)
        allow_asr = bool(getattr(config, "discussion_allow_audio_asr", False))
        allow_visual = bool(getattr(config, "enable_video_visual_understanding", False))
        if not allow_asr:
            result["voice"]["reason"] = "disabled"
        if not allow_visual:
            result["visual"]["reason"] = "disabled"
        if not allow_asr and not allow_visual:
            raise ValueError("media_processing_disabled")
        if not note_id or not source_key.startswith(f"xiaohongshu:{note_id}:") or len(source_key) > 180:
            raise ValueError("source_identity_mismatch")
        url = checked_media_url(note.get("media_url"))
        duration = float(note.get("duration") or 0)
        if not math.isfinite(duration) or not 0 < duration <= MAX_DURATION:
            raise ValueError("video_duration_outside_limit")
        size = int(note.get("media_size") or 0)
        if size < 0 or size > MAX_BYTES:
            raise ValueError("media_size_outside_limit")
        ffmpeg = find_ffmpeg()
        if not ffmpeg or not Path(ffmpeg).is_file():
            raise ValueError("ffmpeg_unavailable")
        async with self._slot:
            if self._closed:
                raise ValueError("pipeline_closed")
            directory = self._root / ("job_" + uuid.uuid4().hex)
            directory.mkdir()
            owner = None
            try:
                owner = (directory / ".owner.lock").open("xb+")
                owner.write(b"1")
                owner.flush()
                owner.seek(0)
                if sys.platform == "win32":
                    import msvcrt

                    msvcrt.locking(owner.fileno(), msvcrt.LK_NBLCK, 1)
                else:
                    import fcntl

                    fcntl.flock(owner, fcntl.LOCK_EX | fcntl.LOCK_NB)
                media = directory / "source.mp4"
                identity = source_key
                if note.get("used_login"):
                    identity += ":private:" + sha256(umo.encode()).hexdigest()
                downloaded = None

                async def acquire():
                    nonlocal downloaded
                    if downloaded is None:
                        await asyncio.wait_for(self._download(url, media), timeout=DOWNLOAD_TIMEOUT)
                        try:
                            actual, sound = await probe_local_video(ffmpeg, media)
                        except VisualReadError as exc:
                            if str(exc) == "download_is_not_video":
                                raise ValueError("download_is_not_video") from None
                            raise
                        if not 0 < actual <= MAX_DURATION or abs(actual - duration) > max(5, duration * 0.05):
                            raise ValueError("downloaded_duration_mismatch")
                        downloaded = actual, sound
                    return downloaded

                @asynccontextmanager
                async def load():
                    probe = await acquire()
                    if not (allow_asr and allow_visual and probe[1]):
                        yield media, probe, None
                        return
                    # Detached ASR pins its input with a hard link when possible. Keep the
                    # original single-linked for OCR and the strict job-directory cleanup.
                    with tempfile.TemporaryDirectory(prefix="xhs-video-") as work:
                        source = Path(work) / "input.mp4"
                        await finish_thread(shutil.copyfile, media, source)
                        yield source, probe, None

                evidence = await self.services.visual.read_local(
                    None, source_key=identity, load=load, umo=umo, event=event, detail=detail,
                    allow_audio=allow_asr, allow_visual=allow_visual, remember=not note.get("used_login"),
                )
                if not video_allowed(note, umo, self.services.config):
                    raise ValueError("public_access_unverified")
                if evidence.get("source_key") != identity:
                    raise ValueError("xiaohongshu_media_identity_mismatch")
                evidence["source_key"] = source_key
                actual = evidence.get("duration") or (downloaded[0] if downloaded else 0)
                if not 0 < actual <= MAX_DURATION or abs(actual - duration) > max(5, duration * 0.05):
                    raise ValueError("downloaded_duration_mismatch")
                has_audio = evidence.get("has_audio", bool(downloaded and downloaded[1]))
                result["duration"] = actual
                visual_text = evidence.get("visual_text")
                if visual_text:
                    ref = evidence.get("ref")
                    result["visual"] = {**evidence, "note_id": note_id, "transcript": "",
                                        "text": visual_text + (f"\n重看引用 {ref}" if ref else "")}
                elif allow_visual:
                    result["visual"]["reason"] = "visual_read_failed"
                speech = evidence.get("transcript") or ""
                segments = timed_segments(speech, actual)
                if speech and segments:
                    normalized = normalize_segments(segments, actual, text_limit=len(speech), segment_limit=len(segments))
                    validate_transcript(speech, actual)
                    result.update(
                        text=speech, segments=normalized, basis="video_asr",
                        truncated=any(row.get("truncated") for row in normalized),
                        voice={"status": "ready"},
                    )
                elif not allow_asr:
                    result["voice"]["reason"] = "disabled"
                else:
                    result["voice"]["reason"] = "empty_transcript" if has_audio else "audio_stream_unavailable"
                if allow_asr and allow_visual and result["voice"].get("reason") == "empty_transcript":
                    result["ocr"] = {
                        "status": "unavailable",
                        "source_key": source_key,
                        "note_id": note_id,
                        "reason": "ocr_read_failed",
                    }
                    try:
                        from .xhs_ocr import read_screen_subtitles

                        async def read_ocr():
                            async with AckSession(event, services=self.services):
                                return await extract_ocr()

                        async def extract_ocr():
                            await acquire()
                            ocr = await read_screen_subtitles(
                                media=media,
                                directory=directory,
                                duration=actual,
                                ffmpeg=ffmpeg,
                                run_ffmpeg=run_ffmpeg,
                            )
                            if not isinstance(ocr, dict):
                                raise TypeError("invalid_ocr_evidence")
                            if ocr.get("status") != "ready":
                                code = str(ocr.get("reason") or "ocr_unavailable")
                                raise ValueError(
                                    code if re.fullmatch(r"[a-z_]{1,80}", code) else "ocr_unavailable"
                                )
                            text = ocr.get("text")
                            sampling = ocr.get("sampling_seconds")
                            frame_count = ocr.get("frames_processed")
                            language = ocr.get("language")
                            if (
                                not isinstance(text, str)
                                or not text.strip()
                                or isinstance(sampling, bool)
                                or not isinstance(sampling, (int, float))
                                or not math.isfinite(sampling)
                                or sampling <= 0
                                or type(frame_count) is not int
                                or not 0 < frame_count <= 300
                                or not isinstance(language, str)
                                or not language
                                or len(language) > 32
                                or ocr.get("region") != "lower_40_percent"
                            ):
                                raise ValueError("invalid_ocr_evidence")
                            normalized = normalize_segments(ocr.get("segments"), actual)
                            if not normalized or any(row["end"] > actual for row in normalized):
                                raise ValueError("invalid_ocr_timestamps")
                            return dict(
                                text=text[:18000],
                                segments=normalized,
                                basis="screen_ocr",
                                truncated=bool(ocr.get("truncated"))
                                or len(text) > 18000
                                or any(row.get("truncated") for row in normalized),
                                ocr={
                                    "status": "ready",
                                    "source_key": source_key,
                                    "note_id": note_id,
                                    "language": language,
                                    "sampling_seconds": float(sampling),
                                    "region": "lower_40_percent",
                                    "frames_processed": frame_count,
                                },
                            )

                        # Only validated screen text is reusable. The video and work path stay local.
                        screen = await self.services.video_cache.evidence(("xhs-screen", identity), read_ocr, event=event)
                        screen.pop("cache_hit", None)
                        result.update(deepcopy(screen))
                    except Exception as exc:
                        code = str(exc)
                        result["ocr"]["reason"] = (
                            code
                            if isinstance(exc, ValueError) and re.fullmatch(r"[a-z_]{1,80}", code)
                            else "ocr_read_failed"
                        )
                if result["visual"].get("status") == "ready" and not result["text"]:
                    result["basis"] = "visual_only"
                if result["basis"] != "unavailable":
                    result["status"] = "ready"
                else:
                    result["reason"] = "speech_and_visual_unavailable"
            finally:
                if owner is not None:
                    owner.close()
                self._remove_job(directory)

    async def _download(self, url: str, target: Path) -> None:
        await download_cdn(
            [url], target, check=checked_media_url, referer="https://www.xiaohongshu.com/",
            timeout=DOWNLOAD_TIMEOUT, limit=MAX_BYTES, error=ValueError,
        )

    async def close(self) -> None:
        """Stop accepting jobs and wait for active processes and directories to close."""
        self._closed = True
        await cancel_tasks(*self._tasks)
