"""Read bounded video frames as evidence, independently of audio transcripts."""

from __future__ import annotations

import asyncio
import math
import re
import tempfile
import time
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import aiohttp

from .api.endpoints import get_video_playback
from .video_evidence import MAX_SPARSE_SECONDS
from .core.logging import get_logger
from .core.tasks import cancel_tasks
from .public_http import public_target
from .media_io import VisualReadError, download_cdn, extract_local_frames, find_ffmpeg, probe_local_video, run_ffmpeg
from .video_routes import MAX_VIDEO_BYTES, SHARED_CACHE, VideoPipeline, joint_deadline, render_evidence

logger = get_logger("MediaSurf/Visual")
MAX_BYTES = MAX_VIDEO_BYTES
MAX_AUDIO_BYTES = 20 * 1024**2
MAX_DURATION = MAX_SPARSE_SECONDS
TOTAL_TIMEOUT = 120
REMOTE_TOTAL_TIMEOUT = 165
DIRECT_REMOTE_TOTAL_TIMEOUT = 220
DOWNLOAD_TIMEOUT = 45
_LIMITATION = (
    "仅抽样读取带时间点的画面，未逐帧观看；画面之间的动作和未采样细节可能遗漏，声音另以字幕或转写为准。"
)


def _checked_cdn_url(value: Any) -> str:
    url = str(value or "")
    try:
        target = public_target(url)
        if target.scheme == "https" and target.port and urlsplit(url).username is None:
            return url
    except ValueError as exc:
        if str(exc) == "nonpublic_media_address":
            raise VisualReadError("nonpublic_media_address") from None
    raise VisualReadError("unsupported_media_host")


def _error_code(exc):
    if isinstance(exc, VisualReadError) and re.fullmatch(r"[a-z_]{1,80}", str(exc)):
        return str(exc)
    status = getattr(exc, "status", None)
    return f"HTTP_{status}" if isinstance(status, int) else type(exc).__name__


class VideoVisualEvidence:
    """Provide a small visual snapshot through the configured image provider."""

    def __init__(self, services: Any) -> None:
        """Keep the shared context and bounded heavy-media concurrency."""
        self.services = services
        self._slot = asyncio.Semaphore(2)
        self._closed = False
        self._tasks: set[asyncio.Task] = set()

    async def read(self, bvid: str, info: Any, umo: str = "", *, event=None, detail=False,
                   allow_audio=None, allow_visual=None, peaks=(), frame_limit=None, surf=False,
                   storyboard_path=None, frame_limit_with_asr=None) -> dict[str, Any]:
        """Read sampled frames without sending messages or changing a transcript."""
        raw = getattr(info, "raw", {}) or {}
        cid = str(raw.get("cid") or "") if isinstance(raw, dict) else ""
        result = {
            "version": 3,
            "status": "unavailable",
            "source_key": f"bilibili:{bvid}:{cid}",
            "bvid": bvid,
            "cid": cid,
            "frames": [],
            "text": "",
            "provider_id": "",
            "limitation": _LIMITATION,
        }
        if self._closed:
            result["reason"] = "reader_closed"
            return result
        config = getattr(self.services, "config", None)
        if allow_audio is None:
            allow_audio = getattr(config, "discussion_allow_audio_asr", True)
        if allow_visual is None:
            allow_visual = getattr(config, "enable_video_visual_understanding", True)
        if not (allow_audio or allow_visual):
            return result
        task = asyncio.current_task()
        if task is not None:
            self._tasks.add(task)
        timeout = DIRECT_REMOTE_TOTAL_TIMEOUT if storyboard_path is not None else REMOTE_TOTAL_TIMEOUT
        from .native_video import extra_timeout
        timeout += extra_timeout(event, config)
        token = joint_deadline.set(asyncio.get_running_loop().time() + timeout)
        try:
            await asyncio.wait_for(self._read(result, info, umo, event=event, detail=detail,
                                              allow_audio=allow_audio, allow_visual=allow_visual,
                                              peaks=peaks, frame_limit=frame_limit, surf=surf,
                                              storyboard_path=storyboard_path, frame_limit_with_asr=frame_limit_with_asr),
                                   timeout=timeout)
        except Exception as exc:
            # Optional third-party vision must never discard valid source text.
            code = _error_code(exc)
            if code == "ffmpeg_unavailable" and extra_timeout(event, config):
                event._native_notice = "未找到 ffmpeg，请检查安装，已回退到常规资料。"
            if not (result.get("visual_text") or result.get("transcript")):
                result.update(status="unavailable", text="", frames=[], reason=code[:80])
            logger.info(f"Video visual unavailable: reason={code[:80]}")
        finally:
            joint_deadline.reset(token)
            if task is not None:
                self._tasks.discard(task)
        return result

    async def _read(self, result, info, umo, *, event, detail, allow_audio, allow_visual, peaks, frame_limit, surf=False,
                    storyboard_path=None, frame_limit_with_asr=None):
        bvid, cid = result["bvid"], result["cid"]
        raw = getattr(info, "raw", {}) or {}
        if (
            not re.fullmatch(r"BV[0-9A-Za-z]{10}", bvid)
            or getattr(info, "bvid", "") != bvid
            or not isinstance(raw, dict)
            or (raw.get("bvid") and raw["bvid"] != bvid)
            or not cid.isdigit()
            or int(cid) <= 0
        ):
            raise VisualReadError("video_identity_mismatch")
        if int(raw.get("state", 0)) != 0 or raw.get("is_upower_exclusive"):
            raise VisualReadError("video_not_public")
        duration = float(getattr(info, "duration", 0) or 0)
        pages = raw.get("pages") or []
        if pages:
            page = next((row for row in pages if str(row.get("cid")) == cid), None)
            if page is None:
                raise VisualReadError("video_page_identity_mismatch")
            duration = float(page.get("duration") or duration)
        if not math.isfinite(duration) or not 0 < duration <= MAX_DURATION:
            raise VisualReadError("video_duration_outside_limit")
        result["duration"] = duration
        page = int(getattr(info, "page", 1))
        alias = f"https://www.bilibili.com/video/{bvid}" + (f"?p={page}" if page > 1 else "")

        def load():
            return self._playback(bvid, cid, duration, allow_visual, allow_audio, storyboard_path is not None)

        result.update(await self._describe(
            None, umo=umo, event=event, detail=detail, alias=alias, source_key=result["source_key"], load=load,
            allow_audio=allow_audio, allow_visual=allow_visual, peaks=peaks, frame_limit=frame_limit,
            surf=surf, storyboard_path=storyboard_path, frame_limit_with_asr=frame_limit_with_asr,
        ))

    @asynccontextmanager
    async def _playback(self, bvid, cid, duration, allow_visual, allow_audio, direct):
        """Only the single-flight leader downloads and holds the bounded media slot."""
        ffmpeg = find_ffmpeg()
        if not ffmpeg or not Path(ffmpeg).is_file():
            raise VisualReadError("ffmpeg_unavailable")
        async with self._slot:
            if self._closed:
                raise VisualReadError("reader_closed")
            payload = await asyncio.wait_for(
                get_video_playback(self.services.http_client, bvid, cid),
                timeout=15,
            )
            data = payload.get("data") or {}
            if (data.get("bvid") and str(data["bvid"]) != bvid) or (
                data.get("cid") and str(data["cid"]) != cid
            ):
                raise VisualReadError("playback_identity_mismatch")
            playback_duration = float(data.get("timelength", 0) or 0) / 1000
            if not math.isfinite(playback_duration) or abs(playback_duration - duration) > max(
                5, duration * 0.05
            ):
                raise VisualReadError("playback_duration_mismatch")
            dash = data.get("dash") or {}
            tracks = [
                row for row in dash.get("video", [])
                if str(row.get("mimeType") or row.get("mime_type") or "") == "video/mp4"
                and 0 < int(row.get("height") or 0) <= 720
                and 0 < int(row.get("bandwidth") or 0) * duration / 8 <= MAX_BYTES
            ]
            tracks.sort(key=lambda row: (
                not str(row.get("codecs") or "").lower().startswith("avc1"),
                -int(row["height"]), int(row["bandwidth"]),
            ))
            audio = [
                row for row in dash.get("audio", [])
                if str(row.get("mimeType") or row.get("mime_type") or "") == "audio/mp4"
                and 0 < int(row.get("bandwidth") or 0) * duration / 8 <= MAX_AUDIO_BYTES
            ]
            audio_urls = self._track_urls(min(audio, key=lambda row: int(row["bandwidth"]))) if audio else []
            urls = self._track_urls(tracks[0]) if tracks else []
            if not urls:
                streams = data.get("durl") or []
                if (len(streams) == 1 and "mp4" in str(data.get("format") or "")
                        and 0 < int(streams[0].get("size") or 0) <= MAX_BYTES):
                    urls = [streams[0].get("url")]
            if allow_visual and not urls:
                logger.warning("Bilibili track=video reason=no_stream")
            if allow_audio and not audio_urls and not urls:
                logger.warning("Bilibili track=audio reason=no_stream")
            if not urls and not audio_urls:
                raise VisualReadError("bounded_mp4_stream_unavailable")
            temporary_root = Path(self.services.data_dir) / "video_visual_tmp"
            temporary_root.mkdir(parents=True, exist_ok=True)
            with tempfile.TemporaryDirectory(prefix="read_", dir=temporary_root) as temporary:
                directory = Path(temporary)
                (directory / ".owner.lock").touch(exist_ok=False)
                media = directory / "source.mp4"
                sound = directory / "audio.m4a"

                async def download(urls, path, seconds, *, audio_only=False):
                    track = "audio" if audio_only else "video"
                    try:
                        async with asyncio.timeout(seconds):
                            for url in urls[:3]:
                                try:
                                    await self._download([url], path, bvid)
                                    actual, has_audio = await self.probe_local(ffmpeg, path, require_video=not audio_only)
                                    if abs(actual - duration) <= max(5, duration * 0.05) and (has_audio or not audio_only):
                                        return actual, has_audio
                                    logger.warning("Bilibili track=%s reason=probe_mismatch", track)
                                except (VisualReadError, OSError, TimeoutError, aiohttp.ClientError, ValueError) as exc:
                                    if audio_only and isinstance(exc, VisualReadError) and exc.args == ("subtitles_already_available",):
                                        return
                                    logger.warning("Bilibili track=%s reason=%s", track, _error_code(exc))
                                path.unlink(missing_ok=True)
                    except TimeoutError:
                        logger.warning("Bilibili track=%s reason=TimeoutError", track)

                async with asyncio.TaskGroup() as group:
                    video_job = group.create_task(download(urls if allow_visual or not audio_urls else (),
                                                           media, DOWNLOAD_TIMEOUT))
                    audio_job = group.create_task(download(audio_urls if allow_audio else (), sound, 25, audio_only=True))
                video_probe, sound_probe = video_job.result(), audio_job.result()
                has_video, has_sound = video_probe is not None, sound_probe is not None
                if not has_video and has_sound and allow_visual:
                    logger.warning("Bilibili degradation=audio_only")
                if not direct and has_video and has_sound and media.stat().st_size + sound.stat().st_size <= MAX_BYTES:
                    combined = directory / "complete.mp4"
                    try:
                        await run_ffmpeg(ffmpeg, [
                            "-loglevel", "error", "-f", "mov", "-i", str(media),
                            "-f", "mov", "-i", str(sound), "-map", "0:V:0", "-map", "1:a:0",
                            "-map_metadata", "-1", "-c", "copy", "-movflags", "+faststart", str(combined),
                        ], timeout=12)
                        if 0 < combined.stat().st_size <= MAX_BYTES:
                            media, video_probe, has_sound = combined, (video_probe[0], True), False
                    except (VisualReadError, OSError, TimeoutError) as exc:
                        logger.debug("Video merge unavailable (%s)", type(exc).__name__)
                yield media if has_video else None, video_probe, (sound, sound_probe) if has_sound else None

    @staticmethod
    def _track_urls(track):
        urls = [track.get("baseUrl") or track.get("base_url"),
                *(track.get("backupUrl") or track.get("backup_url") or [])[:2]]
        return list(dict.fromkeys(url for url in urls if isinstance(url, str) and url))

    async def _describe(self, media, *, umo, event, detail, alias, allow_audio, allow_visual, question="", peaks=(),
                        frame_limit=None, surf=False, storyboard_path=None, frame_limit_with_asr=None,
                        source_probe=None, separate_audio=None, source_key="", load=None, alignment=None,
                        subtitle_cap=None, remember=True):
        config = self.services.config
        if allow_audio is None:
            allow_audio = getattr(config, "discussion_allow_audio_asr", True)
        if allow_visual is None:
            allow_visual = getattr(config, "enable_video_visual_understanding", True)
        pipeline = VideoPipeline(self.services.astrbot_context, cache=getattr(self.services, "video_cache", SHARED_CACHE),
                                 config=lambda: self.services.config)
        outcome = await pipeline.describe(
            media, event=event, umo=umo, detail=detail, question=question, source_key=source_key, load=load,
            alias=alias, peaks=peaks, frame_limit=frame_limit, source_probe=source_probe, remember=remember,
            alignment=alignment, subtitle_cap=subtitle_cap, native_current=bool(event and not surf and (
                source_key.startswith("bilibili:") or
                (getattr(event, "_native_card_target", None) and event._native_card_target[0] in {"douyin", "kuaishou"}
                 and source_key in {event._native_card_target[1], "kuaishou:" + event._native_card_target[1]}))),
            allow_audio=allow_audio, allow_visual=allow_visual, surf=surf, separate_audio=separate_audio,
            storyboard_path=storyboard_path, frame_limit_with_asr=frame_limit_with_asr,
        )
        answer = outcome.get("text") or ""
        transcript = outcome.get("transcript") or ""
        storyboard = outcome.get("storyboard_path")
        return {
            "status": "ready" if answer or transcript or storyboard else "unavailable",
            "text": render_evidence(outcome)[:10000] if answer or transcript else "",
            "visual_text": answer, "transcript": transcript, "ref": outcome.get("ref", ""),
            "provider_id": outcome.get("provider_id", ""),
            "route": outcome.get("route", "metadata"),
            "cache_hit": outcome.get("cache_hit", False),
            **{k: outcome[k] for k in ("duration", "has_audio", "degradation") if k in outcome},
            "scenes": outcome.get("scenes", ()), "frames": [], "sample_times": outcome.get("sample_times", ()),
            "alignment_status": "timed" if outcome.get("sample_times") and alignment else "unaligned",
            **({"storyboard_path": storyboard} if storyboard else {}),
        }

    async def read_local(self, media, *, source_key, duration=None, umo="", event=None, detail=False,
                         question="", allow_audio=None, allow_visual=None, source_probe=None, load=None, remember=True):
        """Use an existing local file or let the cache leader acquire one on demand."""
        result = {"version": 3, "status": "unavailable", "source_key": source_key,
                  "frames": [], "text": "", "visual_text": "", "transcript": "", "limitation": _LIMITATION}
        from .native_video import extra_timeout
        started = time.monotonic()
        task = asyncio.current_task()
        if task is not None:
            self._tasks.add(task)
        try:
            local = Path(media) if media is not None else None
            if self._closed or (load is None) != (local is not None):
                return result
            if local is not None:
                if (local.is_symlink() or not local.is_file() or duration is None
                        or not math.isfinite(duration) or not 0 < duration <= MAX_DURATION):
                    return result
                result["duration"] = duration
            result.update(await asyncio.wait_for(self._describe(
                local, umo=umo, event=event, detail=detail, alias=source_key, source_key=source_key, allow_audio=allow_audio,
                allow_visual=allow_visual, question=question, source_probe=source_probe, load=load, remember=remember,
            ), timeout=TOTAL_TIMEOUT + extra_timeout(event, self.services.config)))
            record_media = getattr(self.services, "record_media", None)
            if record_media and result["status"] == "ready":
                platform = source_key.partition(":")[0]
                if platform in {"http", "https"} and "douyin" in (urlsplit(source_key).hostname or ""):
                    platform = "douyin"
                record_media("evidence", platform, "", result["route"], started,
                             reference=result["ref"], cache_hit=result["cache_hit"])
        except Exception as exc:
            if load is not None:
                raise  # Preserve the caller's handling of access failures and download errors.
            logger.info(f"Video local evidence unavailable: {type(exc).__name__}")
        finally:
            if task is not None:
                self._tasks.discard(task)
        return result

    probe_local = staticmethod(probe_local_video)
    extract_local_frames = staticmethod(extract_local_frames)

    async def _download(self, urls: list[str], target: Path, bvid: str) -> None:
        await download_cdn(
            urls[:3], target, check=_checked_cdn_url, referer=f"https://www.bilibili.com/video/{bvid}",
            timeout=DOWNLOAD_TIMEOUT, limit=MAX_AUDIO_BYTES if target.suffix == ".m4a" else MAX_BYTES,
        )

    async def close(self) -> None:
        """Cancel this instance's active reads before a plugin reload."""
        self._closed = True
        await cancel_tasks(*self._tasks)
