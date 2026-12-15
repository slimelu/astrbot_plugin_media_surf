"""Local FFmpeg and image encoding shared by media readers."""

import asyncio
import base64
import io
import math
import os
import re
import shutil
import signal
import subprocess
import sys
from functools import lru_cache
from pathlib import Path
from urllib.parse import urljoin

import aiohttp
from PIL import Image, ImageOps

from .core.logging import get_logger
from .core.tasks import drain, finish_thread
from .public_http import PublicResolver, bounded_chunks, public_target

logger = get_logger("MediaSurf/MediaIO")
MAX_FRAME_BYTES = 512 * 1024


class VisualReadError(Exception):
    """Carry a stable diagnostic code without URLs, paths, or credentials."""


def _verified_image(data):
    with Image.open(io.BytesIO(data), formats=["JPEG", "PNG", "WEBP", "GIF"]) as image:
        if image.width * image.height > 50_000_000:
            return ""
        if len(data) > 3 * 1024 * 1024 or max(image.size) > 2048:
            image.thumbnail((1600, 1600), Image.Resampling.LANCZOS)
            output = io.BytesIO()
            ImageOps.exif_transpose(image).convert("RGB").save(output, "JPEG", quality=82)
            return image_data_url(output.getvalue())
        mime = "image/jpeg" if image.format == "MPO" else Image.MIME[image.format]
        image.verify()
    return image_data_url(data, mime)


async def download_image(session, url, limit):
    if not url:
        return ""
    try:
        async with asyncio.timeout(12):
            for hop in range(4):
                target = public_target(url)
                if target.raw_host.rstrip(".").lower() == "localhost":
                    return ""
                async with session.get(target, allow_redirects=False) as response:
                    if response.status in {301, 302, 303, 307, 308}:
                        location = response.headers.get("Location")
                        if not location or hop == 3:
                            return ""
                        url = urljoin(url, location)
                        continue
                    if response.status != 200 or not response.content_type.startswith("image/"):
                        return ""
                    data = bytearray()
                    async for chunk in bounded_chunks(response, min(limit, 12 * 1024 * 1024)):
                        data.extend(chunk)
                    break
        return await finish_thread(_verified_image, data)
    except (aiohttp.ClientError, TimeoutError, ValueError, OSError, SyntaxError,
            Image.DecompressionBombError, VisualReadError):
        return ""


async def download_cdn(urls, target, *, check, referer, timeout, limit, error=VisualReadError):
    """Download one bounded track. Validate each CDN hop and roll back partial writes."""
    async with aiohttp.ClientSession(
        connector=aiohttp.TCPConnector(resolver=PublicResolver(error), limit=1),
        timeout=aiohttp.ClientTimeout(total=timeout, connect=10, sock_read=12),
        trust_env=False, cookie_jar=aiohttp.DummyCookieJar(), auto_decompress=False,
    ) as session:
        headers = {"Referer": referer, "User-Agent": "Mozilla/5.0", "Accept-Encoding": "identity"}
        for index, initial in enumerate(urls):
            url = initial
            try:
                for _ in range(4):
                    url = check(url)
                    async with session.get(public_target(url), allow_redirects=False, headers=headers) as response:
                        if response.status in {301, 302, 303, 307, 308} and response.headers.get("Location"):
                            url = urljoin(url, response.headers["Location"])
                            continue
                        response.raise_for_status()
                        encoding = response.headers.get("Content-Encoding", "identity").lower()
                        if response.status != 200 or encoding != "identity":
                            raise error("invalid_media_response")
                        handle = target.open("xb")
                        try:
                            with handle:
                                async for chunk in bounded_chunks(
                                    response, limit, error_type=error, error_message="media_size_outside_limit",
                                ):
                                    handle.write(chunk)
                                if not handle.tell():
                                    raise error("empty_media_download")
                        except BaseException:
                            target.unlink(missing_ok=True)
                            raise
                        return
                raise error("too_many_media_redirects")
            except (aiohttp.ClientError, TimeoutError, ValueError, VisualReadError):
                if index == len(urls) - 1:
                    raise
    raise error("media_download_unavailable")


@lru_cache(maxsize=1)
def find_ffmpeg() -> str | None:
    """Prefer the system FFmpeg, falling back to the bundled executable."""

    executable = shutil.which("ffmpeg") or shutil.which("ffmpeg.exe")
    if executable:
        return executable
    try:
        import imageio_ffmpeg

        return imageio_ffmpeg.get_ffmpeg_exe()
    except Exception:  # pragma: no cover - optional wheel
        logger.warning("imageio-ffmpeg unavailable")
        return None


async def _collect(process, stream, limit, overflow):
    output = bytearray()
    while chunk := await stream.read(8192):
        if len(output) + len(chunk) > limit:
            raise overflow
        output.extend(chunk)
    await process.wait()
    return bytes(output)


async def run_media_worker(*args, timeout, limit, error, payload=None, tree=False, **options):
    """Bound worker output while reading, even if the worker stalls."""
    if payload is not None:
        options["stdin"] = asyncio.subprocess.PIPE
    process = await spawn_media_process(
        *args, tree=tree, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL, **options,
    )
    try:
        async with asyncio.timeout(timeout):
            if payload is not None:
                process.stdin.write(payload)
                process.stdin.close()
            output = await _collect(process, process.stdout, limit, ValueError(error))
        if process.returncode:
            raise ValueError(error)
        return output
    finally:
        await stop_process(process, tree=tree)


async def run_ffmpeg(
    executable: str,
    arguments: list[str],
    *,
    timeout: float,
    allow_nonzero: bool = False,
    diagnostic_limit: int = 64 * 1024,
) -> bytes:
    """Run a local-media subprocess with bounded output and cancellation."""
    process = await spawn_media_process(
        executable, "-nostdin", "-hide_banner", "-protocol_whitelist", "file,pipe", *arguments,
        stdout=asyncio.subprocess.DEVNULL,
        stderr=asyncio.subprocess.PIPE,
    )
    try:
        async with asyncio.timeout(timeout):
            output = await _collect(process, process.stderr, diagnostic_limit, VisualReadError("ffmpeg_diagnostic_limit"))
        if process.returncode and not allow_nonzero:
            raise VisualReadError("ffmpeg_failed")
        return output
    finally:
        await stop_process(process)


async def spawn_media_process(*args, tree=False, **options) -> asyncio.subprocess.Process:
    """Reap a process even when cancellation arrives before its handle."""
    if sys.platform == "win32":
        options["creationflags"] = options.get("creationflags", 0) | subprocess.CREATE_NO_WINDOW
    elif tree:
        options["start_new_session"] = True
    options.setdefault("stdin", asyncio.subprocess.DEVNULL)
    spawn = asyncio.create_task(asyncio.create_subprocess_exec(*args, **options))
    try:
        process = await drain(spawn)
    except asyncio.CancelledError:
        if not spawn.cancelled() and spawn.exception() is None:
            await stop_process(spawn.result(), tree=tree)
        raise
    if tree and sys.platform == "win32":
        # The download worker cannot start helpers until we send its stdin payload.
        try:
            import win32api
            import win32job

            job = win32job.CreateJobObject(None, "")
            info = win32job.QueryInformationJobObject(job, win32job.JobObjectExtendedLimitInformation)
            info["BasicLimitInformation"]["LimitFlags"] |= win32job.JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
            win32job.SetInformationJobObject(job, win32job.JobObjectExtendedLimitInformation, info)
            handle = win32api.OpenProcess(0x101, False, process.pid)  # SET_QUOTA | TERMINATE
            try:
                win32job.AssignProcessToJobObject(job, handle)
            finally:
                handle.Close()
            process._media_surf_job = job
        except Exception as exc:
            logger.debug("Media job unavailable, using taskkill (%s)", type(exc).__name__)
    return process


def _close_job(job):
    import win32api
    import win32event
    import win32job

    # ActiveProcesses can reach zero before Windows closes inherited file handles.
    handles = []
    try:
        for pid in win32job.QueryInformationJobObject(job, win32job.JobObjectBasicProcessIdList):
            try:
                handles.append(win32api.OpenProcess(0x100000, False, pid))  # SYNCHRONIZE
            except win32api.error:
                pass  # Already exited.
    except win32job.error as exc:
        logger.warning("Media job enumeration failed (%s)", exc.winerror)
    finally:
        job.Close()
    try:
        if handles and win32event.WaitForMultipleObjects(handles[:64], True, 2000) == win32event.WAIT_TIMEOUT:
            logger.warning("Timed out waiting for media workers to exit")
    except win32event.error as exc:
        logger.warning("Media job wait failed (%s)", exc.winerror)
    finally:
        for handle in handles:
            handle.Close()


async def stop_process(process: asyncio.subprocess.Process, *, tree=False) -> None:
    """Stop and reap a child before its caller removes the media files."""
    job = vars(process).pop("_media_surf_job", None)
    if job is None and process.returncode is not None and all(
        stream is None or stream.at_eof() for stream in (process.stdout, process.stderr)
    ):
        return

    async def drain_and_wait() -> None:
        if job is not None:
            await asyncio.to_thread(_close_job, job)
        if process.returncode is None:
            if tree and job is None and sys.platform == "win32":
                taskkill = str(Path(os.environ["SystemRoot"]) / "System32" / "taskkill.exe")
                try:
                    killer = await asyncio.create_subprocess_exec(
                        taskkill, "/F", "/T", "/PID", str(process.pid),
                        stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL,
                        creationflags=subprocess.CREATE_NO_WINDOW,
                    )
                    try:
                        if await asyncio.wait_for(killer.wait(), 3):
                            logger.warning("Media process tree cleanup returned %s", killer.returncode)
                    except TimeoutError:
                        if killer.returncode is None:
                            killer.kill()
                        await killer.wait()
                except OSError as exc:
                    logger.warning("Media process tree cleanup failed (%s)", type(exc).__name__)
            if process.returncode is None:
                try:
                    if tree and sys.platform != "win32":
                        os.killpg(process.pid, signal.SIGKILL)
                    else:
                        process.kill()
                except ProcessLookupError:
                    pass
        try:
            async with asyncio.timeout(1):
                await process.communicate()
        except TimeoutError:
            for stream in (process.stdout, process.stderr):
                if transport := getattr(stream, "_transport", None):
                    transport.close()
        finally:
            await asyncio.wait_for(process.wait(), 2)

    await drain(asyncio.create_task(drain_and_wait()))


def image_data_url(data: bytes, mime: str = "image/jpeg") -> str:
    return f"data:{mime};base64," + base64.b64encode(data).decode("ascii")


def thumbnail_data_url(path: Path) -> str:
    with Image.open(path, formats=["JPEG", "PNG", "WEBP", "GIF"]) as image:
        if image.width * image.height > 20_000_000:
            return ""
        image.thumbnail((1280, 1280))
        buffer = io.BytesIO()
        image.convert("RGB").save(buffer, format="JPEG", quality=80)
    return image_data_url(buffer.getvalue())


async def probe_local_video(
    ffmpeg: str, media: Path, *, input_options: tuple[str, ...] = ("-f", "mov"),
    require_video: bool = True,
) -> tuple[float, bool]:
    metadata = await run_ffmpeg(
        ffmpeg,
        [*input_options, "-i", str(media)],
        timeout=8,
        allow_nonzero=True,
    )
    match = re.search(rb"Duration:\s*(\d+):(\d+):(\d+(?:\.\d+)?)", metadata)
    if not match or require_video and not re.search(rb"Stream #.*Video:", metadata):
        raise VisualReadError("download_is_not_video")
    duration = int(match[1]) * 3600 + int(match[2]) * 60 + float(match[3])
    return duration, bool(re.search(rb"Stream #.*Audio:", metadata))


async def extract_local_frames(
    media: Path, duration: float, directory: Path, *,
    ffmpeg: str, frame_limit: int = 10,
) -> tuple[list[dict], list[str]]:
    count = min(frame_limit, max(1, math.ceil(duration / 5)))
    timestamps = (
        [duration / 2]
        if count == 1
        else [duration * (0.02 + 0.96 * i / (count - 1)) for i in range(count)]
    )
    images = []
    frames = []
    for index, timestamp in enumerate(timestamps):
        path = directory / f"frame_{index:02}.jpg"
        await run_ffmpeg(
            ffmpeg,
            [
                "-ss", f"{timestamp:.3f}", "-f", "mov", "-i", str(media),
                "-map", "0:v:0", "-frames:v", "1", "-an", "-sn", "-dn",
                "-vf", "scale=w='min(960,iw)':h='min(768,ih)':force_original_aspect_ratio=decrease",
                "-q:v", "4", "-threads", "1", "-f", "image2", str(path),
            ],
            timeout=10,
        )
        if not path.is_file() or not 0 < path.stat().st_size <= MAX_FRAME_BYTES:
            raise VisualReadError("frame_size_outside_limit")
        with Image.open(path) as image:
            if image.format != "JPEG" or image.width > 960 or image.height > 768:
                raise VisualReadError("frame_dimensions_outside_limit")
            image.verify()
        seconds = int(timestamp)
        label = f"{seconds // 3600:02}:{seconds // 60 % 60:02}:{seconds % 60:02}"
        frames.append({"timestamp": round(timestamp, 3), "label": label})
        images.append(image_data_url(path.read_bytes()))
    return frames, images
