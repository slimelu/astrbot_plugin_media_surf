"""Local video storyboards, clip extraction, and two-engine speech evidence."""

from __future__ import annotations

import asyncio
import base64
import io
import math
import re
from collections.abc import Awaitable, Callable
from pathlib import Path
from statistics import median
from tempfile import TemporaryDirectory

from PIL import ImageFilter, Image, ImageChops, ImageDraw, ImageFont, ImageOps, ImageStat

from .core.logging import get_logger
from .core.tasks import finish_thread
from .media_io import VisualReadError, find_ffmpeg, image_data_url, probe_local_video, run_ffmpeg
from .transcription.local_audio import transcribe_local_audio


logger = get_logger("MediaSurf/Evidence")
_INPUT_OPTIONS = (
    "-format_whitelist", "mov,mp4,m4a,3gp,3g2,mj2,matroska,webm,avi,mpegts,flv,mpeg,ogg",
)
_TILE = (480, 270)
_FRAME_SCALE = "scale=640:480:force_original_aspect_ratio=decrease,setsar=1"
_FRAME_ARGS = ["-map", "0:V:0", "-an", "-sn", "-dn", "-filter_threads", "1"]
_FRAME_OUTPUT = ["-q:v", "3", "-threads", "1", "-f", "image2"]
_AUDIO_FLAGS = ("-vn", "-sn", "-dn", "-ac", "1", "-ar", "16000")
MAX_SPARSE_SECONDS = 24 * 3600
_MAX_DURATION = 30 * 60
_MAX_REWATCH = 60
_SENSE_CHUNK = 30
_SENSE_FIRST_MAX = 60
_SENSE_TIMEOUT = 18
_SENSE_TOTAL = 75
_SENSE_LONG_BATCH = 3
_TRANSCRIPT_MAX = 24000
_LOCAL_ERRORS = (OSError, ValueError, TimeoutError, VisualReadError)
_SCENE_SCORE = re.compile(rb"\blavfi.scene_score=([\d.]+)")
_SCENE_LIGHT = re.compile(rb"\bpts_time:([\d.]+)[^\n]*\bmean:\[\s*(\d+)")
_NATIVE_VIDEO_BYTES = 20 * 1024 * 1024

SpeechEngine = Callable[[Path], Awaitable[str | dict]]


def _label(seconds: float) -> str:
    whole = int(seconds)
    return f"{whole // 60:02}:{whole % 60:02}"


async def _scene_candidates(ffmpeg: str, source: Path, duration: float) -> list[float]:
    """Measure changes between keyframes in one pass, including low-contrast fades."""
    try:
        output = await run_ffmpeg(
            ffmpeg,
            ["-loglevel", "info", *_INPUT_OPTIONS, "-skip_frame", "nokey" if duration > 300 else "noref", "-threads", "1",
             "-i", str(source), *_FRAME_ARGS,
             "-vf", f"fps={min(2, 240 / duration):.5f},scale=192:128:force_original_aspect_ratio=decrease:force_divisible_by=2,"
             "format=yuv420p,select='gte(scene,0)*"
             f"if(isnan(prev_selected_t),1,gte(t-prev_selected_t,{duration / 180:.3f}))',"
             "metadata=mode=print:key=lavfi.scene_score,showinfo",
             "-frames:v", "180", "-f", "null", "-"],
            timeout=9, diagnostic_limit=256 * 1024,
        )
    except _LOCAL_ERRORS:
        return []
    scores = [float(score) for score in _SCENE_SCORE.findall(output)]
    samples = _SCENE_LIGHT.findall(output)
    if len(scores) < 2 or len(samples) != len(scores):
        return []
    threshold = max(0.04, min(0.28, 1.5 * median(scores)))
    # The scene filter discounts steady motion, including steady brightness ramps.
    return [float(samples[i][0]) for i in range(1, len(scores))
            if scores[i] >= threshold or abs(int(samples[i][1]) - int(samples[i-1][1])) >= 12]


def pbp_peaks(payload: dict) -> list[float]:
    """Rank points on Bilibili's high-energy curve, including flat-topped peaks."""
    try:
        step = float(payload["step_sec"])
        curve = [float(value) for value in payload["events"]["default"][:10000]]
    except (KeyError, TypeError, ValueError, OverflowError):
        return []
    if not math.isfinite(step) or step <= 0 or not all(map(math.isfinite, curve)):
        return []
    peaks = []
    index = 1
    while index < len(curve) - 1:
        start = index
        while index + 1 < len(curve) and curve[index + 1] == curve[start]:
            index += 1
        if index + 1 < len(curve) and curve[start - 1] < curve[start] > curve[index + 1]:
            peaks.append((curve[start], (start + index) * step / 2))
        index += 1
    return [second for _, second in sorted(peaks, key=lambda entry: (-entry[0], entry[1]))]


def _sample_times(duration: float, scenes: list[float], *, peaks=(), frame_limit=None) -> list[float]:
    default = 6 if duration <= 30 else 9 if duration <= 120 else 12
    count = max(4, min(12, frame_limit)) if frame_limit is not None else default
    last = max(0, duration - min(0.4, duration * 0.12))
    selected = [0.0, last]
    separation = min(2.0, duration / (count * 2))
    if duration > 120:
        for i in range(1, count // 2):
            selected.append(last * i / (count // 2))
        focus = next((s for s in (*peaks, *scenes) if 0 < s < last), None)
        if focus is not None:
            peaks = (focus, focus - 3, focus + 3, *peaks)
    baseline = len(selected)
    for second in peaks:
        if separation < second < last and min(abs(second - other) for other in selected) >= separation:
            selected.append(second)
            if len(selected) >= baseline + max(1, count // 3):
                break
    scenes = sorted({second for second in scenes if 0 < second <= last})
    anchors = [last * index / (count * 3) for index in range(1, count * 3)]

    def distance(candidate: float) -> float:
        return min(abs(candidate - known) for known in selected)

    while len(selected) < count:
        pool = [second for second in scenes if distance(second) >= separation] or anchors
        selected.append(max(pool, key=distance))
    return sorted(selected)


def _signature(image):
    thumbnail = image.resize((32, 32), Image.Resampling.BILINEAR)
    light = thumbnail.convert("L")
    mean = ImageStat.Stat(light).mean[0]
    if (mean <= 12 or mean >= 246 or all(high - low <= 12 for low, high in thumbnail.getextrema())):
        # A near-white slide or near-black title card may still carry small text.
        low, high = image.convert("L").getextrema()
        if high - low < 64:
            return None
    small = light.resize((8, 8), Image.Resampling.BILINEAR)
    pixels = small.get_flattened_data() if hasattr(small, "get_flattened_data") else tuple(small.getdata())
    threshold = sum(pixels) / len(pixels)
    return sum((pixel >= threshold) << index for index, pixel in enumerate(pixels)), mean


def frame_signature(path: Path) -> tuple[int, float] | None:
    """Reject near-black, blown-out, or flat frames and return an 8x8 average hash."""
    try:
        with Image.open(path, formats=["JPEG"]) as image:
            return _signature(image.convert("RGB"))
    except OSError:
        return None


def _has_frame(path):
    return path.is_file() and 0 < path.stat().st_size <= 512 * 1024


async def _frame(ffmpeg: str, source: Path, output: Path, second: float) -> bool:
    try:
        await run_ffmpeg(
            ffmpeg,
            ["-loglevel", "error", "-ss", f"{second:.3f}", *_INPUT_OPTIONS, "-threads", "1",
             "-i", str(source), *_FRAME_ARGS, "-frames:v", "1", "-vf", _FRAME_SCALE,
             *_FRAME_OUTPUT, str(output)],
            timeout=8,
        )
        return _has_frame(output)
    except _LOCAL_ERRORS:
        return False


async def _batch_frames(ffmpeg, source, directory, start, span, count):
    try:
        await run_ffmpeg(
            ffmpeg,
            ["-loglevel", "error", "-ss", f"{start:.3f}", "-t", f"{span:.3f}",
             *_INPUT_OPTIONS, "-threads", "1", "-i", str(source), *_FRAME_ARGS,
             "-vf", f"fps=1:start_time=0:round=up,{_FRAME_SCALE}", "-frames:v", str(count),
             "-start_number", "0", *_FRAME_OUTPUT, str(directory / "batch-%02d.jpg")],
            timeout=12,
        )
    except _LOCAL_ERRORS:
        pass


def _pick_frames(candidates, frames, signatures):
    settled = set()
    for index, second, path in candidates:
        try:
            with Image.open(path, formats=["JPEG"]) as image:
                image = image.convert("RGB")
                if (quality := _signature(image)) is None:
                    if ImageStat.Stat(image.convert("L")).mean[0] > 12:
                        settled.add(index)
                    continue
                settled.add(index)
                signature, luminance = quality
                # Preserve small high-contrast changes (subtitles and slide text) lost by 8x8 hashes.
                detail = image.convert("L").resize((256, 144), Image.Resampling.BILINEAR)
                if any((signature ^ known).bit_count() <= 5 and abs(luminance - mean) < 18
                       and sum(ImageChops.difference(detail, previous).histogram()[36:]) < 10
                       for known, mean, previous in signatures):
                    continue
                tile = ImageOps.pad(image, _TILE, color=(20, 20, 20))
        except OSError:
            continue
        signatures.append((signature, luminance, detail))
        frames[index] = second, tile
    return settled


def _compose(frames: list[tuple[float, Image.Image]], output: Path, dense: bool) -> None:
    columns = 4 if dense and len(frames) > 18 else 3
    rows = math.ceil(len(frames) / columns) if dense else max(3, math.ceil(len(frames) / columns))
    with Image.new("RGB", (columns * _TILE[0], rows * _TILE[1]), (20, 20, 20)) as canvas:
        try:
            font = ImageFont.load_default(size=25)
        except TypeError:  # Pillow < 10.1
            font = ImageFont.load_default()
        for index, (second, tile) in enumerate(frames):
            draw = ImageDraw.Draw(tile)
            label = _label(second)
            _, _, width, height = draw.textbbox((0, 0), label, font=font)
            draw.rounded_rectangle((10, 10, 28 + width, 27 + height), radius=5, fill=(12, 12, 12))
            draw.text((19, 12), label, font=font, fill="white")
            canvas.paste(tile, (index % columns * _TILE[0], index // columns * _TILE[1]))
        canvas.save(output, format="JPEG", quality=86, optimize=True)


async def hd_frame(source, output, second):
    """Decode one bounded, non-upscaled frame from local media only."""
    ffmpeg = find_ffmpeg()
    if not ffmpeg or not math.isfinite(second) or not 0 <= second <= 86400:
        return False
    try:
        await run_ffmpeg(ffmpeg, [
            "-loglevel", "error", "-ss", f"{second:.3f}", "-protocol_whitelist", "file",
            *_INPUT_OPTIONS, "-threads", "1", "-i", str(source), *_FRAME_ARGS,
            "-frames:v", "1", "-vf",
            "scale='min(1920,iw)':'min(1080,ih)':force_original_aspect_ratio=decrease:force_divisible_by=2",
            *_FRAME_OUTPUT, str(output)], timeout=10)
        return output.is_file() and 0 < output.stat().st_size <= 5 * 1024**2
    except _LOCAL_ERRORS:
        return False


def dense_text_frame(tiles):
    scores = [sum(tile.convert("L").filter(ImageFilter.FIND_EDGES).histogram()[90:]) / math.prod(tile.size)
              for tile in tiles]
    return scores.index(max(scores)) if scores and max(scores) >= 0.08 else None


async def storyboard(
    source: str | Path, output: str | Path, *, offset: float = 0, dense: bool = False,
    probe: tuple[float, bool] | None = None, peaks=(), frame_limit=None, tiles=None, sample_times=None, scene_times=None,
) -> Path | None:
    """Write one video contact sheet and label frames against the original timeline."""
    source, output = Path(source), Path(output)
    ffmpeg = find_ffmpeg()
    if not ffmpeg or not math.isfinite(offset) or offset < 0 or source.resolve() == output.resolve():
        return None
    try:
        if probe is None:
            probe = await probe_local_video(ffmpeg, source, input_options=_INPUT_OPTIONS)
        duration, _ = probe
        if not 0 < duration <= (_MAX_REWATCH + 0.3 if dense else MAX_SPARSE_SECONDS):
            return None
        if dense:
            times = list(range(min(_MAX_REWATCH, math.ceil(duration))))
        else:
            scenes = await _scene_candidates(ffmpeg, source, duration)
            if scene_times is not None:
                scene_times.extend(scenes[:64])
            times = _sample_times(duration, scenes,
                                  peaks=peaks, frame_limit=frame_limit)
        with TemporaryDirectory(prefix="video-board-", dir=output.parent) as temporary:
            directory = Path(temporary)
            frames, signatures = {}, []
            candidates = []
            if dense:
                await _batch_frames(ffmpeg, source, directory, times[0], duration, len(times))
                for index, second in enumerate(times):
                    path = directory / f"batch-{index:02}.jpg"
                    if not _has_frame(path):
                        path = directory / f"{index:02}-fallback.jpg"
                        if not await _frame(ffmpeg, source, path, second):
                            continue
                    candidates.append((index, second + offset, path))
                await finish_thread(_pick_frames, candidates, frames, signatures)
            else:
                requested = set(times)
                taken = set()
                settled = set()
                for attempt in range(3):
                    pending = []
                    for index, second in enumerate(times):
                        actual = second + attempt * (-1.2 if second >= duration - 1.2 else 1.2)
                        if (index in settled or not 0 <= actual < duration or actual in taken
                                or (attempt and actual in requested)):
                            continue
                        pending.append((index, actual, directory / f"{index:02}-{attempt}.jpg"))
                    if not pending:
                        break
                    candidates = []
                    for start in range(0, len(pending), 2):
                        batch = pending[start:start + 2]
                        async with asyncio.TaskGroup() as group:
                            jobs = [group.create_task(_frame(ffmpeg, source, path, at)) for _, at, path in batch]
                        for (index, actual, path), job in zip(batch, jobs, strict=True):
                            if job.result():
                                taken.add(actual)
                                candidates.append((index, actual + offset, path))
                    settled.update(await finish_thread(_pick_frames, candidates, frames, signatures))
                    if len(settled) == len(times):
                        break
            if not frames:
                return None
            rendered = directory / "board.jpg"
            ordered = sorted(frames.values(), key=lambda frame: frame[0])
            await finish_thread(_compose, ordered, rendered, dense)
            if sample_times is not None:
                sample_times.extend(second for second, _ in ordered)
            if tiles is not None:
                tiles.extend(tile for _, tile in ordered)
            return rendered.replace(output)
    except _LOCAL_ERRORS:
        return None


async def slice_video(
    source: str | Path, output: str | Path, start_sec: float, end_sec: float, *, audio_path=None,
) -> Path | None:
    """Extract a seek-accurate, bounded MP4 without leaving a partial destination."""
    source, output = Path(source), Path(output)
    if (not math.isfinite(start_sec) or not math.isfinite(end_sec)
            or start_sec < 0 or not 0 < end_sec - start_sec <= _MAX_REWATCH
            or source.resolve() == output.resolve()):
        return None
    ffmpeg = find_ffmpeg()
    if not ffmpeg:
        return None
    try:
        with TemporaryDirectory(prefix="video-clip-", dir=output.parent) as temporary:
            clip = Path(temporary) / "clip.mp4"
            extra = ["-ss", f"{start_sec:.3f}", *_INPUT_OPTIONS, "-i", str(audio_path)] if audio_path else []
            await run_ffmpeg(
                ffmpeg,
                ["-loglevel", "error", "-ss", f"{start_sec:.3f}", "-to", f"{end_sec:.3f}",
                 *_INPUT_OPTIONS, "-threads", "1", "-i", str(source),
                 *extra, "-t", f"{end_sec-start_sec:.3f}", "-map", "0:V:0", "-map", "1:a:0" if extra else "0:a:0?", "-sn", "-dn",
                 "-filter_threads", "1", "-vf",
                 "scale='min(1920,iw)':'min(1080,ih)':force_original_aspect_ratio=decrease:force_divisible_by=2",
                 "-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p", "-threads", "1",
                 "-c:a", "aac", "-movflags", "+faststart", str(clip)],
                timeout=25,
            )
            duration, _ = await probe_local_video(ffmpeg, clip)
            if not 0 < duration <= _MAX_REWATCH + 0.3:
                return None
            return clip.replace(output)
    except _LOCAL_ERRORS:
        return None


async def _audio_file(
    ffmpeg: str, source: Path, output: Path, start: float, duration: float,
) -> bool:
    codec = ("-c:a", "pcm_s16le") if output.suffix == ".wav" else ("-b:a", "48k")
    try:
        await run_ffmpeg(
            ffmpeg,
            ["-loglevel", "error", "-ss", f"{start:.3f}", *_INPUT_OPTIONS,
             "-threads", "1", "-i", str(source), "-map", "0:a:0", "-t", f"{duration:.3f}",
             *_AUDIO_FLAGS, *codec, str(output)],
            timeout=20,
        )
        return output.is_file() and output.stat().st_size > 0
    except _LOCAL_ERRORS:
        return False


def frame_urls(tiles):
    images = []
    for tile in tiles:
        with io.BytesIO() as buf:
            tile.save(buf, format="JPEG", quality=86)
            images.append(image_data_url(buf.getvalue()))
    return images


async def native_audio(source, directory, probe):
    # Explicit long-form audio requests are capped below 8 MiB at 48 kbps.
    if not probe or not probe[1] or not 0 < probe[0] <= 1350:
        return None
    ffmpeg = find_ffmpeg()
    output = directory / "native.mp3"
    if ffmpeg and await _audio_file(ffmpeg, source, output, 0, probe[0]):
        if 0 < output.stat().st_size <= 8 * 1024 * 1024:
            return base64.b64encode(await finish_thread(output.read_bytes)).decode("ascii")
    return None


async def native_video(source, directory, probe, *, allow_audio=True, separate_audio=None):
    """Bound native input independently of the source size and user audio preference."""
    if not probe or not 0 < probe[0] <= 180 or not (ffmpeg := find_ffmpeg()):
        return None
    output = Path(directory) / "native.mp4"
    extra = []
    audio = ["-an"]
    if allow_audio and (separate_audio or probe[1]):
        if separate_audio:
            extra = [*_INPUT_OPTIONS, "-threads", "1", "-i", str(separate_audio[0])]
        audio = ["-map", "1:a:0" if extra else "0:a:0", "-c:a", "aac", "-ac", "1", "-ar", "16000", "-b:a", "32k"]
    try:
        await run_ffmpeg(ffmpeg, [
            "-loglevel", "error", *_INPUT_OPTIONS, "-threads", "1", "-i", str(source), *extra,
            "-map", "0:V:0", *audio, "-sn", "-dn", "-map_metadata", "-1", "-t", f"{probe[0]:.3f}",
            "-filter_threads", "1", "-vf",
            "fps=2,scale=640:360:force_original_aspect_ratio=decrease:force_divisible_by=2,setsar=1",
            "-c:v", "libx264", "-preset", "veryfast", "-crf", "28", "-pix_fmt", "yuv420p",
            "-maxrate", "720k", "-bufsize", "1440k", "-threads", "1", "-movflags", "+faststart",
            "-fs", str(_NATIVE_VIDEO_BYTES + 1), str(output),
        ], timeout=20)
        if 0 < output.stat().st_size <= _NATIVE_VIDEO_BYTES:
            return await finish_thread(lambda: base64.b64encode(output.read_bytes()).decode("ascii"))
    except _LOCAL_ERRORS:
        pass
    return None


def _timed_line(start: float, end: float, text: str) -> str:
    cleaned = " ".join(text.split())
    return f"[{_label(start)}-{_label(math.ceil(end))}] {cleaned}"


def _bcut_lines(result: str | dict, duration: float, offset: float) -> str:
    if isinstance(result, str):
        return _timed_line(offset, offset + duration, result)[:_TRANSCRIPT_MAX] if result.strip() else ""
    if not isinstance(result, dict):
        return ""
    lines = []
    for segment in result.get("segments") or []:
        if not isinstance(segment, dict):
            continue
        start, end, text = segment.get("start"), segment.get("end"), segment.get("text")
        if (isinstance(start, (int, float)) and isinstance(end, (int, float))
                and 0 <= start < duration and start <= end <= duration + 1 and isinstance(text, str) and text.strip()):
            lines.append(_timed_line(offset + start, offset + min(end, duration), text))
    full_text = result.get("full_text")
    if not lines and isinstance(full_text, str) and full_text.strip():
        lines.append(_timed_line(offset, offset + duration, full_text))
    return "\n".join(lines)[:_TRANSCRIPT_MAX]


async def transcribe_video(
    source: str | Path, *, sensevoice: SpeechEngine | None = None,
    bcut: SpeechEngine | None = transcribe_local_audio, offset: float = 0,
    tmp_dir: str | Path | None = None, budget: float = 100, require_video: bool = True,
    probe: tuple[float, bool] | None = None, short_threshold: int = _SENSE_FIRST_MAX,
) -> str:
    """Prefer SenseVoice for short videos and BCut for long ones. Allow silent chunks inside usable transcripts."""
    source = Path(source)
    ffmpeg = find_ffmpeg()
    if not ffmpeg or not math.isfinite(offset) or offset < 0:
        return ""
    try:
        if probe is None:
            probe = await probe_local_video(
                ffmpeg, source, input_options=_INPUT_OPTIONS, require_video=require_video,
            )
        duration, has_audio = probe
    except _LOCAL_ERRORS:
        return ""
    if (sensevoice is None and bcut is None) or not has_audio or not 0 < duration <= _MAX_DURATION:
        return ""

    with TemporaryDirectory(prefix="video-audio-", dir=tmp_dir) as temporary:
        directory = Path(temporary)
        deadline = asyncio.get_running_loop().time() + budget

        def remaining():
            return max(0, deadline - asyncio.get_running_loop().time())

        async def read_bcut(seconds) -> str:
            if bcut is None:
                return ""
            path = directory / "complete.mp3"
            try:
                async with asyncio.timeout(seconds):
                    if await _audio_file(ffmpeg, source, path, 0, duration):
                        result = await bcut(path)
                        return _bcut_lines(result, duration, offset)
            except Exception as exc:
                logger.debug("BCut evidence unavailable (%s)", type(exc).__name__)
            return ""

        async def read_sensevoice(seconds) -> str:
            lines = {}

            async def read_chunk(start: int) -> None:
                end = min(start + _SENSE_CHUNK, duration)
                path = directory / f"sense-{start:04}.wav"
                if not await _audio_file(ffmpeg, source, path, start, end - start):
                    return
                try:
                    text = await asyncio.wait_for(sensevoice(path), timeout=_SENSE_TIMEOUT)
                except Exception as exc:
                    logger.debug("Speech chunk unavailable (%s)", type(exc).__name__)
                    return
                if not isinstance(text, str) or not text.strip():
                    return
                lines[start] = _timed_line(start + offset, end + offset, text)

            starts = range(0, math.ceil(duration), _SENSE_CHUNK)
            batch_size = _SENSE_LONG_BATCH if duration > short_threshold else 2
            try:
                async with asyncio.timeout(min(_SENSE_TOTAL, seconds)):
                    for index in range(0, len(starts), batch_size):
                        batch = starts[index:index + batch_size]
                        await asyncio.gather(
                            *(read_chunk(start) for start in batch),
                            return_exceptions=True,
                        )
            except TimeoutError:
                pass
            if not lines or (len(starts) > 1 and sum(len(v.split("] ", 1)[-1].strip()) for v in lines.values()) < 3):
                return ""
            return "\n".join(lines[start] for start in sorted(lines))[:_TRANSCRIPT_MAX]

        if sensevoice is None:
            return await read_bcut(remaining())
        if bcut is None:
            return await read_sensevoice(remaining())
        first_slot = remaining() * 0.55
        if duration > short_threshold:
            return await read_bcut(first_slot) or await read_sensevoice(remaining())
        return await read_sensevoice(first_slot) or await read_bcut(remaining())
