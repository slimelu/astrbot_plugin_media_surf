"""Isolated metadata-only yt-dlp worker. Never let yt-dlp fetch arbitrary redirects."""
import asyncio
import io
import json
from pathlib import Path
import sys
from urllib.parse import urljoin

import httpx
from yt_dlp import YoutubeDL
from yt_dlp.extractor.youtube import YoutubeIE
from yt_dlp.extractor.tiktok import TikTokIE
from yt_dlp.networking import Request, Response

if __name__ == "__main__":
    # -I excludes cwd and PYTHONPATH. Load only the plugin's existing media package.
    sys.path.insert(0, sys.argv[1])
    import media
    media.__path__.append(str(Path(__file__).parent))
    from media.overseas_http import MIB, REDIRECTS, proxy, target, web
else:
    from .overseas_http import MIB, REDIRECTS, proxy, target, web


class PublicDL(YoutubeDL):
    def urlopen(self, req):
        req = Request(req) if isinstance(req, str) else req
        req.headers.setdefault("User-Agent", self.params["http_headers"]["User-Agent"])
        return asyncio.run(self.fetch(req))

    async def fetch(self, req):
        route = proxy()
        url = req.url
        if req.method not in {"GET", "POST"}:
            raise ValueError("method")
        async with asyncio.timeout(9):
            for _ in range(5):
                origin = target(url, self.domains)
                pinned = await web._pin_target(origin)
                headers = {k: v for k, v in req.headers.items()
                           if k.lower() in ("user-agent", "accept", "content-type", "origin", "referer")
                           or k.lower().startswith("x-youtube-")}
                headers.update({"Host": origin.raw_authority, "Accept-Encoding": "identity"})
                request = httpx.Request(req.method, str(pinned), headers=headers, content=req.data,
                                        extensions={"sni_hostname": origin.raw_host})
                endpoint = web._SocksProxy(route) if route and route.startswith("socks") else route
                async with httpx.AsyncHTTPTransport(proxy=endpoint, trust_env=False) as transport:
                    try:
                        response = await transport.handle_async_request(request)
                    except (httpx.ConnectError, httpx.ProxyError):
                        if not route:
                            raise
                        route = None
                        continue
                    try:
                        status = response.status_code
                        if status in REDIRECTS and req.method == "GET" and response.headers.get("location"):
                            url = urljoin(str(origin), response.headers["location"])
                            continue
                        if (status != 200 or response.headers.get("Content-Encoding", "identity") != "identity"
                                or response.headers.get("cf-mitigated") == "challenge"):
                            raise ValueError("restricted or unexpected response")
                        buf = bytearray()
                        async for chunk in response.aiter_raw():
                            if len(buf) + len(chunk) > 6*MIB:
                                raise ValueError("metadata limit")
                            buf.extend(chunk)
                        return Response(io.BytesIO(buf), str(origin), dict(response.headers))
                    finally:
                        await response.aclose()
        raise ValueError("too many redirects")


def extract(platform, url):
    cls, domains = {
        "youtube": (YoutubeIE, ("youtube.com", "googlevideo.com", "youtubei.googleapis.com")),
        "tiktok": (TikTokIE, ("tiktok.com", "tiktokv.com", "tiktokcdn.com", "tiktokcdn-us.com")),
    }[platform]
    opts = dict(quiet=True, no_warnings=True, cachedir=False, skip_download=True, noplaylist=True, geo_bypass=False,
                js_runtimes={}, remote_components=set(), extractor_retries=0, retries=0,
                ignore_no_formats_error=True, socket_timeout=8)
    with PublicDL(opts, auto_init=False) as dl:
        dl.domains = domains
        dl.add_info_extractor(cls())
        data = dl.extract_info(url, download=False, process=False, ie_key=cls.ie_key())
        if not data or data.get("_type", "video") != "video" or data.get("is_live"):
            return {}
        result = {k: data.get(k) for k in ("id", "title", "description", "uploader", "duration")}
        keys = ("url", "height", "ext", "acodec", "vcodec", "protocol", "filesize", "tbr", "has_drm")
        result["formats"] = [{k: f.get(k) for k in keys} for f in list(data.get("formats") or [])[:200]]
        for key in ("subtitles", "automatic_captions"):
            result[key] = {lang: [{"url": f.get("url"), "ext": f.get("ext")} for f in tracks
                                  if f.get("ext") in ("json3", "vtt")]
                           for lang, tracks in (data.get(key) or {}).items()
                           if isinstance(lang, str) and len(lang) <= 32 and lang != "live_chat"}
        return result


if __name__ == "__main__":
    from yt_dlp.globals import plugin_dirs
    plugin_dirs.value = []
    output = json.dumps(extract(*sys.argv[2:]), ensure_ascii=True)
    if len(output) <= 2*MIB:
        sys.stdout.write(output + "\n")
