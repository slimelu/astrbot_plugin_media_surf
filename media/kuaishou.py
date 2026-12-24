"""Read only the public work in Kuaishou's mobile INIT_STATE."""
import re
from urllib.parse import urlsplit

from . import domestic_http as http
from .public_http import as_dict, as_list, embedded_json

REFERER = "https://www.kuaishou.com/"
IMAGE_DOMAINS = ("yximgs.com", "kwimgs.com", "kwaicdn.com")
_MOBILE = {"m.gifshow.com", "v.m.chenzhongtech.com", "m.kuaishou.com"}
_PATHS = {
    "v.kuaishou.com": r"/[A-Za-z0-9_-]{4,64}/?",
    "www.kuaishou.com": r"/(?:short-video|f)/[A-Za-z0-9_-]{5,64}/?",
    "kuaishou.com": r"/(?:short-video|f)/[A-Za-z0-9_-]{5,64}/?",
    **{host: r"/fw/photo/[A-Za-z0-9_-]{5,64}/?" for host in _MOBILE},
}


def target(value):
    url = http.share_url(value, tuple(_PATHS))
    parts = urlsplit(url)
    pattern = _PATHS.get(parts.hostname)
    if pattern and re.fullmatch(pattern, parts.path):
        return parts._replace(query="", path=parts.path.rstrip("/")).geturl()


def _urls(values):
    for entry in as_list(values)[:8]:
        raw = entry if isinstance(entry, str) else as_dict(entry).get("url")
        if url := http.clean_url(raw, IMAGE_DOMAINS):
            yield url


def _atlas(atlas):
    for path in as_list(atlas.get("list"))[:64]:
        image = ""
        if isinstance(path, str) and path.startswith("/") and not path.startswith("//"):
            for host in as_list(atlas.get("cdn"))[:4]:
                if isinstance(host, str) and re.fullmatch(r"[a-zA-Z0-9.-]+", host):
                    if image := http.clean_url(f"https://{host}{path}", IMAGE_DOMAINS):
                        break
        yield image


def parse_html(body, url):
    state = embedded_json(body, r"\bwindow\.INIT_STATE\s*=\s*")
    rows = [row for row in as_dict(state).values() if isinstance(row, dict) and as_dict(row.get("photo"))]
    # photoId is numeric, whereas /fw/photo/ uses an encoded id. Never guess between works.
    if len(rows) != 1 or rows[0].get("result") != 1:
        raise ValueError("no unambiguous work")
    row = rows[0]
    photo = row["photo"]
    if photo.get("photoStatus", 0) != 0:
        raise ValueError("unavailable work")
    atlas = as_dict(row.get("atlas")) or as_dict(as_dict(photo.get("ext_params")).get("atlas"))
    video = photo.get("photoType") == "VIDEO" and not atlas.get("list")
    if video:
        images = list(_urls(photo.get("coverUrls")))[:1]
        streams = list(dict.fromkeys(_urls(photo.get("mainMvUrls"))))[:3]
    else:
        images = list(_atlas(atlas))
        streams = []
    caption = photo["caption"].strip()[:4000] if isinstance(photo.get("caption"), str) else ""
    if not (caption or any(images) or streams):
        raise ValueError("empty work")
    return dict(platform="kuaishou", basis="post", url=url, referer=REFERER,
                title=caption[:160] or "快手作品", author=str(photo.get("userName") or "")[:120],
                text=caption, images=images, douyin_video=video, video_urls=streams)


async def read(value):
    start = target(value)
    identity = None

    def validate(url):
        nonlocal identity
        canonical = target(url)
        if not canonical or http.clean_url(url, tuple(_PATHS)) != url:
            return False
        if urlsplit(canonical).path.startswith(("/short-video/", "/fw/photo/")):
            key = canonical.rsplit("/", 1)[1]
            identity = identity or key
            return identity == key
        return identity is None

    try:
        _, body = await http.page(start, validate)
        if not identity:
            raise ValueError("missing work id")
        return parse_html(body, REFERER + "short-video/" + identity)
    except http.ERRORS:
        return dict(platform="kuaishou", basis="unavailable", url=start or "", text="暂时无法读取快手作品")


async def fetch_video(url, path, *, max_bytes=http.VIDEO_BYTES):
    await http.download(url, path, IMAGE_DOMAINS, REFERER, max_bytes)
