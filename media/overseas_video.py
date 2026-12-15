"""Bounded subtitle, progressive MP4 and finite VOD handling."""
import asyncio
import html
import json
import os
from contextlib import asynccontextmanager
from pathlib import Path
import re
import subprocess
import sys
from tempfile import TemporaryDirectory
from urllib.parse import urljoin

from . import daily_brief_web as web
from .media_io import VisualReadError, find_ffmpeg, probe_local_video, run_ffmpeg, spawn_media_process, stop_process
from .overseas_http import ERRORS, MIB, Restricted, get, proxy, target
from .public_http import as_dict, as_list

LIMIT = 48 * MIB
MAX_SECONDS = 600
CDNS = {
    "youtube": ("googlevideo.com",),
    "tiktok": ("tiktok.com", "tiktokcdn.com", "tiktokcdn-us.com", "tiktokv.com", "tiktokcdn-eu.com"),
    "x": ("video.twimg.com",), "reddit": ("v.redd.it",),
}


async def metadata(platform, url):
    script = Path(__file__).with_name("overseas_extract.py")
    root = Path(web.__file__).resolve().parents[1]
    async with asyncio.timeout(24):
        proc = await spawn_media_process(
            sys.executable, "-I", "-B", str(script), str(root), platform, url,
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL,
            env={**os.environ, "HTTPS_PROXY": proxy() or ""},
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        try:
            raw, _ = await proc.communicate()
            if proc.returncode or len(raw) > 2*MIB:
                raise ValueError("metadata unavailable")
            return as_dict(json.loads(raw))
        finally:
            if proc.returncode is None:
                await stop_process(proc)


def parse_caption(raw, ext):
    if ext == "json3":
        events = as_list(as_dict(json.loads(raw)).get("events"))
        lines = ["".join(str(as_dict(s).get("utf8") or "") for s in as_list(as_dict(e).get("segs")))
                 for e in events]
    else:
        vtt = raw.decode("utf-8-sig").replace("\r", "")
        if not vtt.startswith("WEBVTT"):
            return ""
        lines = [re.sub(r"<[^>]*>", "", block.partition("-->")[2].partition("\n")[2])
                 for block in vtt.split("\n\n") if "-->" in block]
    clean = []
    for line in lines:
        text = web.compact(html.unescape(line), 2000)
        if text and (not clean or text != clean[-1]):
            clean.append(text)
    return "\n".join(clean)[:12000]


async def captions(data):
    for key in ("subtitles", "automatic_captions"):
        languages = as_dict(data.get(key))
        choices = [k for k in languages if k.split("-")[0] in {"en", "zh"}]
        choices.sort(key=lambda k: (not k.startswith("zh"), k not in ("zh", "zh-Hans", "en", "en-orig")))
        distinct = {}
        for lang in choices:
            if languages[lang]:
                distinct.setdefault(lang.split("-")[0], lang)
        for lang in distinct.values():
            tracks = [f for f in as_list(languages[lang]) if as_dict(f).get("ext") in ("json3", "vtt")]
            for fmt in sorted(tracks, key=lambda f: f["ext"] != "json3")[:2]:
                try:
                    raw = await get(fmt.get("url"), ("youtube.com",), MIB)
                    if text := parse_caption(raw, fmt["ext"]):
                        return text, ("官方字幕" if key == "subtitles" else "自动字幕") + " " + lang
                except Restricted:
                    raise
                except ERRORS:
                    pass
    return "", ""


def streams(data, platform):
    duration = data.get("duration")
    if type(duration) not in (float, int) or not 0 < duration <= MAX_SECONDS:
        return []
    video, audio = [], []
    for fmt in map(as_dict, as_list(data.get("formats"))):
        try:
            item = target(fmt.get("url"), CDNS[platform])
        except ValueError:
            continue
        if fmt.get("has_drm") or (fmt.get("filesize") or 0) > LIMIT:
            continue
        hls = fmt.get("protocol") in ("m3u8", "m3u8_native") or ".m3u8" in item.path
        if not hls and (fmt.get("ext") not in ("mp4", "m4a") or fmt.get("protocol") not in ("https", None)):
            continue
        entry = (str(item), hls)
        if fmt.get("vcodec") == "none":
            audio.append((fmt.get("tbr") or 128, entry))
        elif 0 < (height := fmt.get("height") or 0) <= 720:
            video.append(((abs(height - 360), fmt.get("acodec") == "none", hls,
                           fmt.get("tbr") or 500), entry))
    if not video:
        return []
    rank, primary = min(video)
    return [primary, min(audio)[1]] if rank[1] and audio else [primary]


async def download(entry, domains, dest, remaining):
    url, hls = entry
    urls = [url]
    if hls:
        raw, url = await get(url, domains, 256*1024, with_url=True)
        manifest = raw.decode("utf-8-sig")
        lines = [line.strip() for line in manifest.splitlines() if line.strip()]
        if (not lines or lines[0] != "#EXTM3U" or "#EXT-X-ENDLIST" not in lines
                or any(line.startswith(("#EXT-X-KEY", "#EXT-X-BYTERANGE", "#EXT-X-STREAM-INF"))
                       for line in lines)):
            raise ValueError("unsupported HLS")
        urls = []
        for line in lines:
            if line.startswith("#EXT-X-MAP"):
                match = re.fullmatch(r'#EXT-X-MAP:URI="([^"]+)"', line)
                if not match:
                    raise ValueError("unsupported init segment")
                line = match[1]
            if not line.startswith("#"):
                urls.append(urljoin(url, line))
        if not 0 < len(urls) <= 128:
            raise ValueError("segment limit")
    with dest.open("wb") as output:
        for part in urls:
            remaining -= await get(part, domains, remaining, output=output)
    return remaining


async def evidence(platform, selected, pipeline, event, *, source_key="", audio=True, visual=True):
    if not selected or not pipeline or not (audio or visual):
        return {}
    for url, _ in selected[:2]:
        target(url, CDNS[platform])
    source_key = source_key or selected[0][0]

    @asynccontextmanager
    async def load():
        path = board.with_name("video.mp4")
        probe = None
        async with asyncio.timeout(40):
            left = await download(selected[0], CDNS[platform], path, LIMIT)
        if audio and len(selected) > 1:
            try:
                sound = path.with_name("audio.m4a")
                async with asyncio.timeout(20):
                    await download(selected[1], CDNS[platform], sound, left)
                merged = path.with_name("merged.mp4")
                options = ["-format_whitelist", "mov,mp4,m4a,3gp,3g2,mj2,mpegts"]
                if not (ffmpeg := find_ffmpeg()):
                    yield None, None, None
                    return
                await run_ffmpeg(ffmpeg, [
                    "-loglevel", "error", *options, "-i", str(path), *options, "-i", str(sound),
                    "-map", "0:v:0", "-map", "1:a:0", "-c", "copy", "-fs", str(LIMIT), str(merged),
                ], timeout=10)
                if merged.stat().st_size >= LIMIT:
                    raise ValueError("mux size")
                path = merged
            except (*ERRORS, VisualReadError):
                if not visual:
                    raise
                if not (ffmpeg := find_ffmpeg()):
                    yield None, None, None
                    return
                duration, _ = await probe_local_video(ffmpeg, path)
                probe = duration, False
        yield path, probe, None

    with TemporaryDirectory(prefix="overseas-") as directory:
        board = Path(directory) / "board.jpg"
        return await pipeline.describe(
            None, event=event, source_key=source_key, load=load, max_duration=MAX_SECONDS, remember=False,
            allow_audio=audio, allow_visual=visual, frame_limit=8, storyboard_path=board,
        ) | {"board": board_bytes(board)}


def board_bytes(path):
    return path.read_bytes() if path.is_file() and path.stat().st_size <= 4*MIB else b""
