"""Anonymous, bounded video fallback. Only public_http makes network requests."""
import asyncio
from contextlib import asynccontextmanager
from html.parser import HTMLParser
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
from urllib.parse import urljoin

from .video_ack import start_tool, AckSession
from .public_http import anonymous_session, bounded_chunks, public_target, read_text
from .video_routes import MAX_VIDEO_BYTES, VideoPipeline, render_evidence


class Sources(HTMLParser):
    def __init__(self):
        super().__init__()
        self.links = []
        self.player = False

    def handle_starttag(self, tag, attrs):
        row = dict(attrs)
        prop = (row.get("property") or row.get("name") or "").lower()
        if tag == "meta" and prop in {"og:video", "og:video:url", "og:video:secure_url", "twitter:player:stream"}:
            value = row.get("content")
        elif tag in {"video", "source"}:
            value = row.get("src")
            if tag == "source" and (not value or (row.get("type") or "").startswith(("image/", "audio/"))):
                return
        else:
            return
        self.player = True
        if value and len(self.links) < 4 and value not in self.links:
            self.links.append(value)


@asynccontextmanager
async def response(url):
    for _ in range(5):
        target = public_target(url)
        host = target.raw_host.lower().rstrip(".")
        if host == "localhost" or host.endswith(".localhost") or target.port not in (80, 443):
            raise ValueError
        async with anonymous_session().get(target, allow_redirects=False, auto_decompress=False,
                                           headers={"Accept-Encoding": "identity"}, timeout=8) as res:
            if res.status in (301, 302, 303, 307, 308):
                url = urljoin(str(target), res.headers["Location"])
                continue
            if res.status != 200 or res.headers.get("Content-Encoding", "identity") != "identity":
                raise ValueError
            yield target, res
            return
    raise ValueError


async def save(res, stream):
    async for chunk in bounded_chunks(res, MAX_VIDEO_BYTES - stream.tell()):
        stream.write(chunk)


async def download(url, path, *, page=False, master=True, event=None):
    async with response(url) as (target, res):
        mime = res.content_type.lower()
        if page and mime in ("text/html", "application/xhtml+xml"):
            return str(target), await read_text(res, 1_500_000)
        if "mpegurl" in mime or target.path.lower().endswith(".m3u8"):
            playlist = await read_text(res, 128_000)
        else:
            if not (mime.startswith("video/") or (mime == "application/octet-stream"
                    and target.path.lower().endswith((".mp4", ".webm", ".mov")))):
                raise ValueError
            start_tool()
            with path.open("wb") as stream:
                await save(res, stream)
            return
    # Only finite, unencrypted TS VOD. Never give a remote manifest to ffmpeg.
    if not playlist.startswith("#EXTM3U") or re.search(r"#EXT-X-(?:SESSION-KEY|KEY|MAP|BYTERANGE)", playlist):
        raise ValueError
    segments = [s.strip() for s in playlist.splitlines() if s.strip() and not s.lstrip().startswith("#")]
    if master and "#EXT-X-STREAM-INF" in playlist:
        return await download(urljoin(str(target), segments[0]), path, master=False, event=event)
    if "#EXT-X-ENDLIST" not in playlist or not 0 < len(segments) <= 90:
        raise ValueError
    start_tool()
    with path.open("wb") as stream:
        for part in segments:
            async with response(urljoin(str(target), part)) as (_, fragment):
                await save(fragment, stream)


def extract(url, html):
    # Isolate yt-dlp from redirects, nested extractors, local config and cookies.
    args = [sys.executable, "-I", "-B", str(Path(__file__).with_name("offline_extract.py")),
            "--ignore-config", "--no-plugin-dirs", "--no-playlist", "--no-cache-dir",
            "--max-filesize", str(MAX_VIDEO_BYTES), "--socket-timeout", "5", "--quiet", "--skip-download"]
    proc = subprocess.run(args, input=json.dumps([url, html]).encode(), capture_output=True, check=True,
                          timeout=20, shell=False, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
                          env={k: os.environ[k] for k in ("SystemRoot", "TEMP", "TMP") if k in os.environ})
    return json.loads(proc.stdout)


async def fetch(url, path, explicit, event=None):
    async with asyncio.timeout(8):
        page = await download(url, path, page=True, event=event)
    if not page:
        return True
    base, html = page
    if re.search(r"付费观看|会员专享|widevine|\bdrm\b",
                 html, re.I):
        return False
    parser = Sources()
    await asyncio.to_thread(parser.feed, html)
    for value in parser.links:
        try:
            await download(urljoin(base, value), path, event=event)
            return True
        except Exception:
            continue
    stream_hint = re.search(r"\.(?:m3u8|mp4|webm)\b|og:video|jwplayer|videojs", html, re.I)
    if not parser.links and not stream_hint and re.search(r"请先登录|需要登录|sign in to view|login required", html, re.I):
        return False
    if explicit or parser.player or stream_hint or re.search(r"\bplayer\b", html, re.I):
        link = await asyncio.to_thread(extract, base, html)
        if link and link not in {urljoin(base, item) for item in parser.links}:
            await download(link, path, event=event)
            return True
    return False


async def read(services, event, url):
    from .native_video import extra_timeout, owner
    config = services.config
    try:
        explicit = owner(event, config) and ("视频" in event.message_str or getattr(event, "_native_instruction", ""))
        with tempfile.TemporaryDirectory(prefix="public-video-") as tmp:
            path = Path(tmp) / "media.mp4"
            async with AckSession(event, services=services, deferred=True), asyncio.timeout(min(40, config.processing_timeout)):
                if not await fetch(url, path, explicit, event):
                    return ""
            pipeline = VideoPipeline(services.astrbot_context, cache=services.video_cache, config=lambda: services.config)
            async with asyncio.timeout(config.processing_timeout + (extra_timeout(event, config) or (80 if explicit else 0))):
                result = await pipeline.describe(path, event=event, native_current=True,
                                                 allow_visual=config.enable_video_visual_understanding,
                                                 allow_audio=config.discussion_allow_audio_asr)
            return render_evidence(result)
    except Exception:
        return ""
