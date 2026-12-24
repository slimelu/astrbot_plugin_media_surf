"""Read public Zhihu questions, answers and articles."""

import asyncio
import re
from datetime import datetime, timedelta, timezone
from html.parser import HTMLParser
from urllib.parse import urlencode, urlsplit

import aiohttp
from yarl import URL

from .public_http import AnonymousCookie, as_dict, as_list, direct_session, https_url, read_json
from .zhihu_sign import sign

_ORIGIN = "https://www.zhihu.com"
REFERER = _ORIGIN + "/"
IMAGE_DOMAINS = ("zhimg.com",)
_HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/131.0.0.0 Safari/537.36",
    "Referer": REFERER, "Accept": "application/json, text/plain, */*",
}
_ERRORS = (aiohttp.ClientError, TimeoutError, ValueError, RecursionError)
_GUEST = AnonymousCookie()
_QUESTION_UNAVAILABLE = (
    "知乎问题聚合页未开放匿名直读，暂未取得回答正文"
    "（未登录浏览器同样会被 40362 拦截，请勿调用浏览器工具打开该链接；"
    "请直接用内置联网搜索检索该知乎问题链接或题号，"
    "若搜索未收录再自然请对方点进具体回答发带 /answer/ 的链接或截图）。"
)
_ANSWER_FIELDS = "content,author,question,voteup_count,comment_count,paid_info,created_time,updated_time"
_CST = timezone(timedelta(hours=8))


def _dates(data, prefix):
    """Use explicit source timestamps only, in the publication's local time."""
    dates = []
    for label, keys in (("发布", ("created_time", "created", "publishedTime")),
                        ("更新", ("updated_time", "updated", "updatedTime"))):
        for key in keys:
            value = data.get(key)
            if not value or isinstance(value, bool):
                continue
            try:
                if isinstance(value, str) and not value.isdecimal():
                    stamp = datetime.fromisoformat(value)
                    if stamp.tzinfo:
                        stamp = stamp.astimezone(_CST)
                else:
                    seconds = float(value)
                    stamp = datetime.fromtimestamp(seconds / 1000 if seconds >= 10**12 else seconds, _CST)
            except (ValueError, OverflowError, OSError, TypeError):
                continue
            if stamp.year >= 2010:
                dates.append(f"{prefix}{label}：{stamp.date()}")
                break
    return dates


def _identify(url):
    clean = https_url(url, ("zhihu.com",))
    if not clean:
        return None
    parsed = urlsplit(clean)
    if parsed.hostname == "zhuanlan.zhihu.com":
        article = re.fullmatch(r"/p/([0-9]{1,24})/?", parsed.path)
        return ("articles", article[1], "") if article else None
    if parsed.hostname not in {"www.zhihu.com", "zhihu.com", "m.zhihu.com"}:
        return None
    answer = re.fullmatch(r"/(?:question/([0-9]{1,24})/)?answer/([0-9]{1,24})/?", parsed.path)
    if answer:
        return "answers", answer[2], answer[1] or ""
    question = re.fullmatch(r"/question/([0-9]{1,24})/?", parsed.path)
    return ("questions", question[1], "") if question else None


def is_question_link(url):
    identity = _identify(url)
    return bool(identity and identity[0] == "questions")


def target(url):
    identity = _identify(url)
    if not identity:
        return None
    kind, item, qid = identity
    if kind == "articles":
        return f"https://zhuanlan.zhihu.com/p/{item}"
    if kind == "answers":
        return f"{REFERER}question/{qid}/answer/{item}" if qid else f"{REFERER}answer/{item}"
    return f"{REFERER}question/{item}"


class _Body(HTMLParser):
    blocks = {"p", "div", "li", "blockquote", "h1", "h2", "h3", "h4", "pre", "br", "tr", "figure"}

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.chunks = []
        self.images = []
        self.hidden = None

    def handle_starttag(self, tag, attrs):
        if self.hidden:
            return
        if tag in {"script", "style", "noscript"}:
            self.hidden = tag
        if tag in self.blocks:
            self.chunks.append("\n\n" if tag != "br" else "\n")
        if tag != "img":
            return
        attrs = dict(attrs)
        choices = [attrs.get(key) or "" for key in ("data-original", "data-actualsrc", "data-src", "src")]
        if any("/equation" in value and https_url(value, ("zhihu.com",)) for value in choices):
            self.chunks.append(attrs.get("alt") or "")
            return
        if any(re.fullmatch(r"(?:[0-9]|[12][0-9])(?:px)?", attrs.get(key) or "") for key in ("width", "height")):
            return
        for value in choices:
            if image := https_url(value, IMAGE_DOMAINS):
                if not image.split("?", 1)[0].lower().endswith(".svg"):
                    self.images.append(image)
                    break

    def handle_endtag(self, tag):
        if self.hidden == tag:
            self.hidden = None
        if not self.hidden and tag in self.blocks:
            self.chunks.append("\n\n")

    def handle_data(self, data):
        if not self.hidden:
            self.chunks.append(data)


def _body(value):
    parser = _Body()
    parser.feed(value if isinstance(value, str) else "")
    parser.close()
    text = re.sub(r"\n\s*\n+", "\n\n", "".join(parser.chunks)).strip()
    return text, parser.images


async def _issue(session):
    async with session.get(REFERER + "explore", allow_redirects=False) as response:
        response.raise_for_status()
        cookie = response.cookies.get("d_c0")
    return cookie.value.split("|", 1)[0].rstrip("=") if cookie else ""


async def _get(session, url, headers=None):
    async with session.get(URL(url, encoded=True), headers=headers, allow_redirects=False) as response:
        payload = as_dict(await read_json(response, 4 * 1024**2))
    if not payload or payload.get("error"):
        raise ValueError("Zhihu returned no readable payload")
    return payload


async def _signed(session, path, referer, host=_ORIGIN):
    for attempt in range(2):
        dc0 = await _GUEST.get(lambda: _issue(session))
        headers = {
            "Referer": referer, "Cookie": f"d_c0={dc0}", "x-app-za": "OS=Web",
            "x-requested-with": "fetch", "x-zse-93": "101_3_3.0", "x-zse-96": sign(path, dc0),
        }
        try:
            return await _get(session, host + path, headers)
        except aiohttp.ClientResponseError as exc:
            if attempt or exc.status not in {401, 403}:
                raise
            await _GUEST.invalidate(dc0)


async def _api(session, resource, referer, **params):
    path = "/v4/" + resource + "?" + urlencode(params)
    try:
        return await _get(session, "https://api.zhihu.com" + path)
    except _ERRORS:
        return await _signed(session, "/api" + path, referer)


def _check_id(data, identity):
    if str(data.get("id")) != identity:
        raise ValueError("Zhihu content ID mismatch")


async def fetch(session, url):
    kind, item, qid = _identify(url)
    detail, images, metadata = "", [], []
    if kind == "articles":
        try:
            post = await _signed(session, f"/api/v4/articles/{item}", url)
        except _ERRORS:
            post = await _signed(session, f"/api/articles/{item}?ws_qiangzhisafe=0", url,
                                 host="https://zhuanlan.zhihu.com")
        _check_id(post, item)
        title = post.get("title")
    elif kind == "answers":
        post = await _api(session, f"answers/{item}", url, include=_ANSWER_FIELDS)
        _check_id(post, item)
        question = as_dict(post.get("question"))
        if qid and question.get("id") and str(question["id"]) != qid:
            raise ValueError("Zhihu question ID mismatch")
        title = question.get("title")
    else:
        failures = []

        async def part(path, **params):
            try:
                return await _api(session, f"questions/{item}{path}", url, **params)
            except _ERRORS as exc:
                failures.append(exc)
                return {}

        async with asyncio.TaskGroup() as group:
            details = group.create_task(part("", include="detail,answer_count,created,updated_time"))
            answers = group.create_task(part("/answers", limit=1, sort_by="default",
                                            include="data[*].content,author,voteup_count,paid_info,question,created_time,updated_time"))
            question = await details
            if str(question.get("id")) != item:
                question = {}
            elif question.get("answer_count") == 0:
                answers.cancel()
        post = {}
        if question.get("answer_count") != 0:
            rows = as_list(answers.result().get("data"))
            post = as_dict(rows[0]) if rows else {}
            parent = as_dict(post.get("question"))
            if parent.get("id") and str(parent["id"]) != item:
                post = {}
            elif not question and str(parent.get("id")) == item:
                question = parent
            if re.fullmatch(r"[0-9]{1,24}", str(post.get("id"))) and not post.get("content"):
                try:
                    full = await _api(session, f"answers/{post['id']}", url, include=_ANSWER_FIELDS)
                    _check_id(full, str(post["id"]))
                    parent_id = as_dict(full.get("question")).get("id")
                    if not parent_id or str(parent_id) == item:
                        post = full
                except _ERRORS as exc:
                    failures.append(exc)
            if not post.get("content"):
                metadata.append(_QUESTION_UNAVAILABLE)
        title = question.get("title")
        detail, images = _body(question.get("detail"))
        if type(question.get("answer_count")) is int:
            metadata.append(f"回答数：{question['answer_count']}")

    content = post.get("content")
    body, pictures = _body(content if isinstance(content, str) and content else post.get("excerpt"))
    images.extend(pictures)
    if not (detail or body or images):
        if kind == "questions" and failures:
            raise failures[0]
        raise ValueError("Zhihu正文为空")
    dates = _dates(question, "问题") if kind == "questions" else []
    dates.extend(_dates(post, "文章" if kind == "articles" else "回答"))
    text = "\n\n".join(filter(None, (detail, body)))
    if post.get("paid_info") or post.get("is_paid") or post.get("is_truncated"):
        text += "\n\n（盐选/付费内容，当前仅读到公开节选）"
    for key, label in (("voteup_count", "赞同"), ("comment_count", "评论")):
        if type(post.get(key)) is int:
            metadata.append(f"{label}：{post[key]}")
    content = dict(platform="zhihu", basis="post", url=url, referer=REFERER, title=str(title or "知乎内容"),
                   author=str(as_dict(post.get("author")).get("name") or ""), text=text, images=images,
                   metadata=dates + metadata, has_date=bool(dates), http_status=200)
    if kind == "questions":
        content["answer_text"] = body
        if _QUESTION_UNAVAILABLE in metadata:
            content["answer_unavailable"] = True
            if failures:
                content["http_status"] = getattr(failures[0], "status", None)
    return content


async def read(url):
    canonical = target(url)
    status = None
    if canonical:
        try:
            async with direct_session(_HEADERS) as session:
                return await fetch(session, canonical)
        except _ERRORS as exc:
            status = getattr(exc, "status", None)
    return dict(platform="zhihu", basis="unavailable", url=canonical or "", http_status=status,
                text=_QUESTION_UNAVAILABLE if canonical and _identify(canonical)[0] == "questions"
                else "暂时无法读取知乎公开内容。")
