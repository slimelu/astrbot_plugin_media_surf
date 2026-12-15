"""Normalize public post fields. Only media on known CDNs can enter the tool."""
import html
import json
from urllib.parse import urlsplit

from .daily_brief_web import compact
from .public_http import as_dict as obj, as_list as rows
from .overseas_http import get, target, ERRORS, Restricted

PHOTOS = ("pbs.twimg.com", "i.redd.it", "preview.redd.it", "external-preview.redd.it")
VIDEOS = ("video.twimg.com", "v.redd.it")


def safe(url, domains):
    try:
        return str(target(url, domains))
    except ValueError:
        return ""


def media(post, photos, videos):
    images = list(dict.fromkeys(u for v in photos if (u := safe(v, PHOTOS))))[:4]
    video = next((u for v in videos if (u := safe(v, VIDEOS))
                  and urlsplit(u).path.lower().endswith(".mp4")), "")
    if not (post["text"] or images or video):
        raise ValueError("empty post")
    return dict(post, images=images, video=video, basis="post")


def tweet(data, identity, *, quoted=False):
    data = obj(data)
    post = obj(data.get("tweet", data))
    if (not quoted and str(post.get("id") or post.get("tweetID")) != identity):
        raise ValueError("post mismatch")
    author = compact(obj(post.get("author")).get("name") or post.get("user_name"), 100)
    article = obj(post.get("article"))
    title = compact(article.get("title"), 200)
    content = article.get("content")
    blocks = rows(obj(content).get("blocks") or article.get("blocks") or content)
    body = "\n".join(compact(obj(b).get("text"), 3000) for b in blocks[:100]).strip()
    text = compact(post.get("text") or obj(post.get("raw_text")).get("text"), 6000)
    article_body = body or compact(article.get("text") or content or article.get("preview_text"), 9000)
    text = "\n".join(filter(None, [text, title, article_body]))[:11000]
    m = obj(post.get("media"))
    items = [obj(i) for i in rows(m.get("all")) + rows(post.get("media_extended"))]
    photos = [obj(i).get("url") for i in rows(m.get("photos"))]
    photos += [i.get("url") for i in items if i.get("type") in ("image", "photo")]
    videos = []
    for item in [obj(i) for i in rows(m.get("videos"))] + items:
        for fmt in sorted(map(obj, rows(item.get("variants"))),
                          key=lambda f: f["bitrate"] if type(f.get("bitrate")) is int else 10**9):
            videos.append(fmt.get("url"))
        videos.append(item.get("url"))
    for u in rows(post.get("mediaURLs")):
        if safe(u, PHOTOS):
            photos.append(u)
        else:
            videos.append(u)
    quote = obj(post.get("quote") or post.get("qrt"))
    if quote and not quoted:
        try:
            q = tweet(quote, "", quoted=True)
            text += "\n引用 " + q["author"] + " " + q["text"][:3000]
            photos.extend(q["images"])
            if q["video"] and not any(safe(v, VIDEOS) for v in videos):
                text += "\n视频来自引用推文"
                videos.append(q["video"])
        except ValueError:
            pass
    return media(dict(author=author, title=title, text=text.strip()), photos, videos)


async def x_post(user, identity):
    for host in ("api.fxtwitter.com", "api.vxtwitter.com"):
        try:
            data = json.loads(await get(f"https://{host}/{user}/status/{identity}", (host,)))
            if str(obj(data).get("code")) in {"401", "403", "429"}:
                raise Restricted("access restricted")
            return tweet(data, identity)
        except Restricted:
            raise
        except ERRORS:
            continue
    raise ValueError("post unavailable")


def reddit(data, identity):
    def children(index):
        if not isinstance(data, list) or len(data) <= index:
            return []
        return [obj(obj(c).get("data")) for c in rows(obj(obj(data[index]).get("data")).get("children"))]
    post = next(iter(children(0)), {})
    if post.get("id") != identity:
        raise ValueError("post mismatch")
    title = compact(post.get("title"), 300)
    text = compact(post.get("selftext"), 6500)
    photos = [post.get("url_overridden_by_dest") or post.get("url")]
    metadata = obj(post.get("media_metadata"))
    for item in rows(obj(post.get("gallery_data")).get("items"))[:4]:
        key = obj(item).get("media_id")
        if isinstance(key, str):
            photos.append(obj(obj(metadata.get(key)).get("s")).get("u"))
    if not any(safe(v, PHOTOS) for v in photos):
        photos.extend(obj(obj(i).get("source")).get("url") for i in rows(obj(post.get("preview")).get("images")))
    photos = [html.unescape(v) for v in photos if isinstance(v, str)]
    video = obj(obj(post.get("secure_media") or post.get("media")).get("reddit_video"))
    comments = sorted(children(1), key=lambda c: c["score"] if type(c.get("score")) is int else 0, reverse=True)
    top = [v for c in comments if (v := compact(c.get("body"), 500)) and v not in ("[removed]", "[deleted]")][:5]
    text = "\n".join(filter(None, [title, text, *("热评 " + v for v in top)]))
    return media(dict(author=compact(post.get("author"), 100), title=title, text=text),
                 photos, [video.get("fallback_url")])


async def reddit_post(identity):
    url = f"https://www.reddit.com/comments/{identity}/.json?sort=top&limit=10&depth=1&raw_json=1"
    return reddit(json.loads(await get(url, ("www.reddit.com",))), identity)
