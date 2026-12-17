"""Read sampled burned-in captions locally without uploading more images."""

from __future__ import annotations

import asyncio
import json
import math
import os
import re
import shutil
import stat
import sys
import tempfile
from pathlib import Path
from typing import Any

from .core.tasks import cancel_tasks
from .media_io import run_media_worker
from .video_evidence import _INPUT_OPTIONS

_FRAME_LIMIT = 300
_DISK_LIMIT = 32 * 1024 * 1024


async def _run_ocr_worker(manifest: Path) -> bytes:
    """Run the installed Windows OCR engine in a bounded hidden process."""
    if sys.platform != "win32":
        raise ValueError("local_ocr_requires_windows")
    executable = (
        Path(os.environ["SYSTEMROOT"]) / "System32/WindowsPowerShell/v1.0/powershell.exe"
    )
    return await run_media_worker(
        str(executable), "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass",
        "-File", str(Path(__file__).with_suffix(".ps1")), "-ManifestPath", str(manifest),
        timeout=90, limit=2_000_000, error="local_ocr_failed",
    )


async def _read(media: Path, directory: Path, duration: float, ffmpeg: str, run_ffmpeg: Any, *, full_screen=False) -> dict:
    """Extract true timestamped lower-screen frames and recognize their text."""
    if (
        not math.isfinite(duration)
        or not 0 < duration <= 1800
        or media.resolve().parent != directory.resolve()
    ):
        raise ValueError("invalid_ocr_source")
    limit = 12 if full_screen else _FRAME_LIMIT
    crop = "" if full_screen else "crop=iw:ih*0.4:0:ih*0.6,"
    step = max(1.0, duration / limit)
    temporary = Path(tempfile.mkdtemp(prefix="ocr_", dir=directory))
    extraction = None
    try:
        arguments = [
            "-loglevel", "info", "-protocol_whitelist", "file", *_INPUT_OPTIONS, "-i", str(media),
            "-map", "0:v:0", "-an", "-sn", "-dn",
            "-vf",
            f"select='isnan(prev_selected_t)+gte(t-prev_selected_t,{step:.6f})',{crop}scale=w='min(1280,iw)':h=-2,showinfo",
            "-vsync", "0", "-frames:v", str(limit), "-threads", "1",
            "-f", "image2", str(temporary / "frame_%04d.png"),
        ]
        extraction = asyncio.create_task(
            run_ffmpeg(ffmpeg, arguments, timeout=60, diagnostic_limit=256 * 1024)
        )
        while not extraction.done():
            await asyncio.wait({extraction}, timeout=0.05)
            if sum(path.stat().st_size for path in temporary.glob("frame_*.png")) > _DISK_LIMIT:
                raise ValueError("ocr_frame_storage_limit")
        metadata = await extraction
        frames = sorted(temporary.glob("frame_*.png"))
        timestamps = [float(value) for value in re.findall(rb"\bpts_time:([0-9]+(?:\.[0-9]+)?)", metadata)]
        if not frames or len(frames) > _FRAME_LIMIT or len(frames) != len(timestamps):
            raise ValueError("ocr_frame_timing_unavailable")
        if any(not math.isfinite(t) or t < 0 or t > duration + 1.0 for t in timestamps) or timestamps != sorted(
            set(timestamps)
        ):
            raise ValueError("ocr_frame_timing_invalid")
        if sum(path.stat().st_size for path in frames) > _DISK_LIMIT:
            raise ValueError("ocr_frame_storage_limit")
        manifest = temporary / "manifest.json"
        manifest.write_text(
            json.dumps({"frames": [{"index": i, "name": path.name} for i, path in enumerate(frames, 1)]}),
            encoding="utf-8",
        )
        payload = json.loads((await _run_ocr_worker(manifest)).decode("utf-8-sig"))
        rows = payload.get("frames") if isinstance(payload, dict) else None
        if not isinstance(rows, list) or len(rows) != len(frames):
            raise ValueError("ocr_frame_mapping_invalid")
        mapped = {}
        for row in rows:
            if (
                not isinstance(row, dict)
                or type(row.get("index")) is not int
                or not 1 <= row["index"] <= len(frames)
                or row["index"] in mapped
                or not isinstance(row.get("text"), str)
            ):
                raise ValueError("ocr_frame_mapping_invalid")
            text = re.sub(r"\s+", " ", row["text"]).strip()[:1200]
            # Windows OCR inserts spaces between Chinese characters.
            text = re.sub(r"(?<=[\u3400-\u9fff])\s+(?=[\u3400-\u9fff])", "", text)
            mapped[row["index"]] = text
        segments = []
        pieces = []
        used = 0
        truncated = False
        last_index = 0
        for index, timestamp in enumerate(timestamps, 1):
            text = mapped[index]
            if not text:
                continue
            if used + len(text) > 18000:
                truncated = True
                break
            if not segments or text != segments[-1]["text"] or last_index != index - 1:
                pieces.append(text)
            # Keep only observed instants; equal samples do not prove the gap.
            timestamp = min(timestamp, max(0, duration - 0.001))
            segments.append({"start": timestamp, "end": min(timestamp + 0.001, duration), "text": text})
            last_index = index
            used += len(text) + 1
        if not segments:
            raise ValueError("empty_screen_text")
        return {
            "status": "ready",
            "text": "\n".join(pieces),
            "segments": segments,
            "sampling_seconds": step,
            "region": "full_screen" if full_screen else "lower_40_percent",
            "language": "zh-Hans-CN",
            "frames_processed": len(frames),
            "truncated": truncated,
        }
    finally:
        try:
            await cancel_tasks(extraction)
        finally:
            attrs = getattr(temporary.lstat(), "st_file_attributes", 0)
            if (
                temporary.resolve().parent == directory.resolve()
                and not temporary.is_symlink()
                and not attrs & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0)
            ):
                shutil.rmtree(temporary)


async def read_screen_subtitles(
    media: Path, directory: Path, duration: float, ffmpeg: str, run_ffmpeg: Any, *, full_screen=False
) -> dict:
    """Return local OCR evidence, waiting for cleanup even after repeated cancel."""
    job = asyncio.create_task(_read(media, directory, duration, ffmpeg, run_ffmpeg, full_screen=full_screen))
    try:
        return await asyncio.wait_for(asyncio.shield(job), timeout=120)
    except Exception as exc:
        code = (
            str(exc)
            if isinstance(exc, ValueError) and re.fullmatch(r"[a-z_]{1,80}", str(exc))
            else type(exc).__name__
        )
        return {"status": "unavailable", "reason": code, "text": "", "segments": []}
    finally:
        await cancel_tasks(job)
