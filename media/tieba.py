"""Read public Tieba threads through the mobile post API."""

import asyncio
import html
import json
import re
from urllib.parse import parse_qs, urlsplit

import aiohttp

from .public_http import anonymous_session, as_dict, as_list, bounded_chunks, https_url
from .tieba_dive.media import IMAGE_HOSTS as IMAGE_DOMAINS
from .tieba_dive.tieba import ApiError, anonymous_client
from .tieba_dive.wire import app_sign


REFERER = "https://tieba.baidu.com/"
_ENDPOINT = "c.tieba.baidu.com/c/f/pb/page"


def target(url):
    clean = https_url(url, ("tieba.baidu.com",))
    if not clean:
        return None
    parsed = urlsplit(clean)
    if parsed.hostname != "tieba.baidu.com":
        return None
    match = re.fullmatch(r"/p/([0-9]{1,20})/?", parsed.path)
    tid = match[1] if match else parse_qs(parsed.query).get("kz", [""])[0]
    if re.fullmatch(r"[0-9]{1,20}", tid):
        return f"{REFERER}p/{tid}"
    return None


def signed_params(tid):
    params = dict(_client_type="2", _client_version="12.57.1.0", kz=tid,
                  lz="1", pn="1", rn="10", with_floor="1")
    return {**params, "sign": app_sign(params)}


def _unavailable(url, text="暂时无法读取贴吧帖子。"):
    return dict(platform="tieba", basis="unavailable", url=url, text=text)


def _floor(post):
    value = str(post.get("floor") or "")
    return int(value) if re.fullmatch(r"[0-9]{1,10}", value) else 0


def parse_thread(data, url):
    if str(data.get("error_code", 0)) != "0":
        return _unavailable(url, "贴吧帖子可能已被删除。" if str(data.get("error_code")) == "4"
                            else "贴吧暂未返回公开帖子内容。")
    thread = as_dict(data.get("thread"))
    if thread.get("id") and str(thread["id"]) != url.rsplit("/", 1)[-1]:
        return _unavailable(url)
    forum = as_dict(data.get("forum")).get("name")
    posts = sorted(map(as_dict, as_list(data.get("post_list"))), key=_floor)
    author = as_dict(thread.get("author"))
    owner = str(author.get("id") or thread.get("author_id") or "")
    if not owner and posts:
        first = posts[0]
        owner = str(first.get("author_id") or as_dict(first.get("author")).get("id") or "")
    users = {str(user.get("id")): user for user in map(as_dict, as_list(data.get("user_list")))}
    nickname = ""
    paragraphs, images = [], []
    for post in posts:
        post_author = as_dict(post.get("author"))
        uid = str(post.get("author_id") or post_author.get("id") or "")
        if owner and uid and uid != owner:
            continue
        profile = {**users.get(uid, {}), **post_author}
        nickname = nickname or profile.get("name_show") or profile.get("name")
        chunks = []
        for item in map(as_dict, as_list(post.get("content"))):
            kind = str(item.get("type", 0))
            if kind in {"0", "1", "2"}:
                label = str(item.get("text") or item.get("c") or "")
                link = str(item.get("link") or "") if kind == "1" else ""
                chunks.append(f"{label}（{link}）" if label and link and link not in label else label or link)
            elif kind == "3":
                for key in ("origin_src", "big_cdn_src", "cdn_src", "src"):
                    if image := https_url(item.get(key), IMAGE_DOMAINS):
                        images.append(image)
                        break
                else:
                    images.append("")
            elif kind == "5":
                chunks.append("［视频］")
        if paragraph := "".join(chunks).strip():
            paragraphs.append(paragraph)
    if not paragraphs and not any(images):
        return _unavailable(url)
    return dict(platform="tieba", basis="post", url=url, referer=REFERER,
                title=str(thread.get("title") or "贴吧帖子"),
                author=str(author.get("name_show") or nickname or author.get("name") or ""),
                text="\n\n".join(paragraphs), images=images,
                metadata=[f"吧名：{forum}"] if forum else [])


def _hot_comments(posts, owner):
    """Rank only the other authors on the page already fetched for the post."""
    if not owner:
        return []
    replies = [p for p in posts if type(p.get("floor")) is int and p["floor"] > 1
               and p.get("uid") and p["uid"] != owner
               and isinstance(p.get("text"), str) and type(p.get("like_count", 0)) is int
               and type(p.get("sub_count", 0)) is int]
    replies.sort(key=lambda p: (p.get("like_count", 0), p.get("sub_count", 0)), reverse=True)
    comments = []
    for post in replies:
        text = html.unescape(post["text"][:2048])
        text = re.sub(r"[\x00-\x08\x0b\x0c\x0e-\x1f\u200b-\u200f\u202a-\u202e\u2060-\u2069\ufeff]", "", text)
        text = re.sub(r"(?is)<(script|style)\b[^>]*>.*?(?:</\1\s*>|$)", "", text)
        text = re.sub(r"<[^<>]*>|#\([^()\r\n]{1,40}\)", "", text)
        text = " ".join(text.replace("<", "＜").replace(">", "＞").split())
        if not text or text == "［视频］":
            continue
        if len(text) > 200:
            text = text[:199] + "…"
        likes, subs = post.get("like_count", 0), post.get("sub_count", 0)
        detail = f"，{subs}条子回复" if subs else ""
        comments.append(f'{post["floor"]}楼（{likes}赞{detail}）：{text}')
        if len(comments) == 5:
            break
    return comments


async def read(url):
    canonical = target(url)
    if not canonical:
        return _unavailable(url)
    tid = canonical.rsplit("/", 1)[-1]
    try:
        posts = await anonymous_client.posts(tid, all_images=True)
        if main := next((post for post in posts if post["floor"] == 1), None):
            owner = main["uid"]
            selected = [post for post in posts if post is main or (owner and post["uid"] == owner)]
            text = "\n\n".join(post["text"] for post in selected if post["text"])
            images = [image for post in selected for image in post["images"]]
            if text or any(images):
                record = dict(platform="tieba", basis="post", url=canonical, referer=REFERER,
                              title=main.get("title") or "贴吧帖子", author=main.get("name", ""),
                              text=text, images=images, metadata=[])
                if comments := _hot_comments(posts, owner):
                    record["hot_comments"] = comments
                return record
    except (ApiError, OSError, TimeoutError, ValueError, RecursionError):
        pass
    params = signed_params(tid)
    session = anonymous_session()
    for scheme in ("https", "http"):
        try:
            async with session.post(f"{scheme}://{_ENDPOINT}", data=params, allow_redirects=False,
                                    headers={"User-Agent": "bdtb for Android 12.57.1.0"}) as response:
                response.raise_for_status()
                body = bytearray()
                async for chunk in bounded_chunks(response, 4 * 1024**2):
                    body.extend(chunk)
                return await asyncio.to_thread(_parse_json_thread, body, canonical)
        except (aiohttp.ClientError, OSError, TimeoutError, ValueError, RecursionError):
            continue
    return _unavailable(canonical)


def _parse_json_thread(body, url):
    return parse_thread(as_dict(json.loads(body.decode("utf-8", errors="replace"))), url)
