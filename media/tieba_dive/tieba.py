"""Tieba App protobuf and signed form transport."""

import asyncio
import html
import inspect
import json
from astrbot.api import logger
import re
import time
import unicodedata
from dataclasses import dataclass
from html.parser import HTMLParser
from urllib.parse import parse_qs, urlsplit
from urllib.parse import quote, unquote

from ..public_http import anonymous_session
from .media import image_url, jpeg_dimensions

import aiohttp

from .store import bar_key, safe_text
from .wire import Message, WireError, app_sign, field

APP = "https://c.tieba.baidu.com"
WEB = APP
WEB_REFERER_ORIGIN = "https://tieba.baidu.com"
WEB_UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
          "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36")
VERSION = "22.12.1.0"
UA = f"bdtb for Android {VERSION}"
_BODY_LIMIT = 4 * 1024**2
_RISK_CODES = {8, 9, 220034, 429}
_AUTH_CODES = {1, 401, 110001}
_RISK_TEXT = re.compile(r"封禁|禁言|安全验证|验证码|太频繁|过于频繁|操作频繁|频率限制|频控|captcha|rate.limit|too many requests", re.I)
_AUTH_TEXT = re.compile(r"未登录|没有登录|请先登录|登录[态状态已]*失效|not.logged.in|login.required", re.I)

_EMOTICON_NAMES = dict(enumerate((
    "呵呵 哈哈 吐舌 啊 酷 怒 开心 汗 泪 黑线 鄙视 不高兴 真棒 钱 疑问 阴险 吐 咦 委屈 花心 "
    "呼~ 笑眼 冷 太开心 滑稽 勉强 狂汗 乖 睡觉 惊哭 哼 惊讶 喷 爱心 心碎 玫瑰 礼物 彩虹 "
    "星星月亮 太阳 钱币 灯泡 茶杯 蛋糕 音乐 haha 胜利 大拇指 弱 OK"
).split(), 1))
_EMOTICON_NAMES.update({
    66: "小乖", 67: "捂嘴笑", 68: "你懂的", 69: "what", 70: "酸爽", 71: "呀咩爹",
    72: "笑哭", 73: "挖鼻", 74: "犀利", 75: "小红脸", 76: "懒得理",
    85: "暗中观察", 86: "吃瓜", 90: "困成狗", 91: "微微一笑", 92: "托腮", 93: "摊手",
})
_EMOTICON_IDS = {name: number for number, name in _EMOTICON_NAMES.items()}
_EMOTICON_IDS.update({"生气": 31, "笑尿": 72, "doge": 90})
_EMOTICON_MARKER = re.compile(r"#\(([^()\r\n]+)\)")
_OUTBOUND_EMOJI = {
    "笑哭": "😂", "笑尿": "😂", "滑稽": "😏", "捂嘴笑": "🤭", "委屈": "🥺",
    "怒": "😠", "生气": "😠", "疑问": "🤔", "开心": "😊", "哈哈": "😄",
    "惊讶": "😮", "吃瓜": "🍉", "爱心": "❤️", "大拇指": "👍",
}
_OUTBOUND_MARKER = re.compile(r"[#＃][(（]([^()（）\r\n]+)[)）]")
_REPLY_MARKER = re.compile(
    r"[#＃][(（][ \t]*reply[ \t]*[,，](?:"
    r"[ \t]*\r?\n[ \t]*[\w.-]+[ \t]*[,，][^#＃()（）\r\n]*[)）]"
    r"|[^#＃)）\r\n]*[)）]?)"
    r"|\[/?showname(?=\s|\])[^\[\]\r\n]*\]", re.I
)
_GENERIC_EMOTICON = re.compile(r"[一-龥]{1,6}|[a-zA-Z]{1,32}")
_EMOTICON_FILE = re.compile(
    r"(?:^|/)image_(?:emoticon|editoricon)([0-9]{0,3})(?:@2x)?(?:\.(?:png|gif|webp))?(?:[?#].*)?$"
)

_NOT_FOLLOWING_TEXT = re.compile(
    r"(?:未|没|没有)(?:关注|加入)|先(?:关注|加入)|关注.{0,8}(?:后|才能)签到"
    r"|(?:不是|尚非)本吧会员"
)


_RULE_TITLE = re.compile(r"吧规|发言规则|入吧须知|发帖须知|吧务公告|导引|导航|发帖规则|AGENTS|协议|违法", re.I)


def rule_priority(title, bar):
    title = title.casefold()
    if (bar and bar.casefold() in title) or any(term in title for term in ('发言规则', 'agents', '吧规')):
        return 0
    return 2 if any(term in title for term in ('协议', '违法')) else 1


class ApiError(Exception):
    """An explicit server rejection."""

    def __init__(self, code=None, errmsg=""):
        super().__init__("贴吧接口拒绝")
        self.code = code
        self.errmsg = safe_text(errmsg)

    def detail(self, secrets=()):
        code = f" code={self.code}" if re.fullmatch(r"-?[0-9]{1,12}", str(self.code)) else ""
        return type(self).__name__ + code


class AuthError(ApiError):
    pass


class RiskError(ApiError):
    pass


class NotFollowingError(ApiError):
    pass


class ProtocolError(ValueError):
    """An ambiguous or unusable response."""


class UnsupportedFormat(ApiError):
    """HTTP response expressly rejected the submitted method/format."""


def _id(value):
    if isinstance(value, (str, int)) and not isinstance(value, bool):
        value = str(value)
        if re.fullmatch(r"[1-9][0-9]{0,19}", value) and int(value) < 1 << 64:
            return value
    return ""


def _id_number(value):
    if clean := _id(value):
        return int(clean)
    raise ApiError()


def _dict(value):
    return value if isinstance(value, dict) else {}


def _list(value):
    return value if isinstance(value, list) else []


def _text(value):
    return value.strip() if isinstance(value, str) else ""


def _number(value):
    try:
        return int(value)
    except (TypeError, ValueError, OverflowError):
        return 0


def _portrait(value):
    return _text(value).partition("?")[0]


def _identity_json(user):
    user = _dict(user)
    return dict(uid=_id(user.get("id") or user.get("uid")),
                portrait=_portrait(user.get("portrait")),
                name=_text(user.get("name_show") or user.get("name")))


def _identity_pb(user, uid=0):
    return dict(uid=_id(uid or user.number(2)),
                portrait=_portrait(user.string(5)),
                name=user.string(4) or user.string(3))


def _select_user(embedded, users, uid):
    chosen = uid or embedded.number(2)
    item = _identity_pb(embedded, chosen)
    directory = users.get(chosen, {})
    return {key: value or directory.get(key, "") for key, value in item.items()}


def _native_emoticon(body, *fields):
    for value in fields:
        if isinstance(value, str) and (match := _EMOTICON_FILE.search(value)):
            name = _EMOTICON_NAMES.get(int(match[1] or "1"))
            if name:
                return f"#({name})"
    name = re.sub(r"^(?:#\(|\[)|[)\]]$", "", body.strip())
    return f"#({name})" if name in _EMOTICON_IDS else body


def clean_outbound_emoticons(text):
    def replace(match):
        name = match[1]
        if name in _EMOTICON_IDS or _GENERIC_EMOTICON.fullmatch(name):
            return _OUTBOUND_EMOJI.get(name, "")
        return match[0]

    cleaned = _REPLY_MARKER.sub(" ", _OUTBOUND_MARKER.sub(replace, text))
    if cleaned != text:
        cleaned = "\n".join(re.sub(r"[ \t]{2,}", " ", line).strip(" \t")
                            for line in cleaned.split("\n")).strip()
    return cleaned


def _web_content(text, *, rich=False):
    text = clean_outbound_emoticons(text.replace("\r\n", "\n").replace("\r", "\n"))
    text = re.sub(r"^(?:[ \t]*\n)+|\n[ \t\n]*\Z", "", text)
    text = re.sub(r"\n(?:[ \t]*\n)+", "\n", text)
    if rich:
        return {"content": text, "rich_text": "1"}
    return {"content": text}



def _message_text(parts, *, all_images=False):
    text, urls = [], []
    image_count = 0
    for part in parts:
        if isinstance(part, dict):
            kind = _number(part.get('type', part.get('kind')))
            plain, label = part.get('text'), part.get('c')
            body = plain or label
            body = body if isinstance(body, str) else ""
            candidates = (part.get(key) for key in ('origin_src', 'big_cdn_src', 'cdn_src', 'src'))
            if kind == 2:
                body = _native_emoticon(label if isinstance(label, str) and label else body,
                                        plain, label, *candidates)
        elif isinstance(part, Message):
            kind = part.number(1)
            plain, label = part.string(2), part.string(11)
            body = plain or label
            candidates = (part.string(field_id) for field_id in (25, 9, 8, 4))
            if kind == 2:
                body = _native_emoticon(label or plain, plain, label, *candidates)
        else:
            continue
        if kind == 3:
            image_count += 1
            url = next((url for raw in candidates if (url := image_url(raw))), '')
            if all_images or (url and url not in urls and len(urls) < 3):
                urls.append(url)
        elif kind in {0, 1, 2, 4, 9, 18, 27}:
            text.append(body)
        elif all_images and kind == 5:
            text.append("［视频］")
    caption = f"[含{image_count}张配图]" if image_count and not all_images else ""
    return "".join(text).strip() + caption, urls


def _text_parts(parts):
    return _message_text(parts)[0]


def _reply_name(value):
    return "".join(char for char in _text(value) if unicodedata.category(char)
                   not in {"Cc", "Cf", "Cs", "Zl", "Zp"}).strip()


def _reply_text(text):
    text = html.unescape(unquote(text))
    text = _EMOTICON_MARKER.sub(
        lambda match: _EMOTICON_NAMES.get(_EMOTICON_IDS.get(match[1]), match[0]), text)
    text = unicodedata.normalize("NFKC", text).casefold()
    return "".join(char for char in text if char.isalnum())


def _post(message, users=None, *, sub=False, all_images=False):
    uid_field, author_field = (4, 7) if sub else (19, 23)
    text, images = _message_text(message.children(2 if sub else 5), all_images=all_images)
    return dict(pid=_id(message.number(1)),
                floor=message.number(6 if sub else 3),
                created_at=message.number(3 if sub else 4),
                text=text, images=images,
                like_count=message.child(9 if sub else 37).number(1),
                sub_count=0 if sub else message.number(13),
                **_select_user(message.child(author_field), users or {}, message.number(uid_field)))


def _users(data, number):
    return {item.number(2): _identity_pb(item) for item in data.children(number) if item.number(2)}


def _complete_page(page):
    return (page.number(5) == 1 and page.number(3) in (0, 1)
            and not page.number(6) and not page.number(7))


def _find_post(posts, pid):
    return next((post for post in posts if post["pid"] == pid), None)


def _is_risk(code, message):
    return code in _RISK_CODES or bool(_RISK_TEXT.search(message))


def _check_error(code, message="", *, signing=False):
    if _is_risk(code, message):
        raise RiskError(code, message)
    if code in _AUTH_CODES or _AUTH_TEXT.search(message):
        raise AuthError(code, message)
    if signing and _NOT_FOLLOWING_TEXT.search(message):
        raise NotFollowingError(code, message)
    if code:
        raise ApiError(code, message)


def _json_object(raw):
    try:
        payload = json.loads(raw)
    except (ValueError, UnicodeDecodeError, RecursionError):
        raise ProtocolError("贴吧返回了无法识别的响应") from None
    if not isinstance(payload, dict):
        raise ProtocolError("贴吧返回了无法识别的响应")
    return payload


def _json_codes(payload):
    error = _dict(payload.get("error"))
    data = _dict(payload.get("data"))
    return tuple(_number(code) for code in (
        payload.get("no"), payload.get("err_code"), payload.get("error_code"), payload.get("errno"),
        error.get("errno"), error.get("error_code"), data.get("errno"), data.get("error_code"),
    ) if code is not None and str(code).strip().lstrip("-").isdecimal())


def _json_data(raw, *, already_signed=False):
    payload = _json_object(raw)
    nested_error = _dict(payload.get("error"))
    data = _dict(payload.get("data"))
    checks = [payload, data]
    checks.extend(_dict(source.get(key)) for source in (payload, data) for key in ("info", "vcode"))
    message = " ".join(filter(None, (_text(payload.get("error_msg")), _text(nested_error.get("error_msg")),
                                     _text(data.get("error_msg")), _text(payload.get("error")),
                                     _text(payload.get("errmsg")), _text(payload.get("err_msg")), _text(payload.get("msg")),
                                     _text(nested_error.get("errmsg")), _text(nested_error.get("err_msg")), _text(nested_error.get("msg")),
                                     _text(data.get("errmsg")), _text(data.get("err_msg")), _text(data.get("msg")),
                                     *(_text(item.get("str_reason")) for item in checks[2:]))))
    codes = _json_codes(payload)
    code = next((value for value in codes if value and not (already_signed and value == 160002)), 0)
    if any(_number(item.get("need_vcode")) or str(item.get("need_vcode")).strip().lower() == "true"
           or _text(item.get("vcode_pic_url")) for item in checks):
        raise RiskError(code, message or "需要验证码")
    risk_code = next((value for value in codes if value in _RISK_CODES), None)
    auth_code = next((value for value in codes if value in _AUTH_CODES), None)
    _check_error(risk_code or auth_code or code, message, signing=already_signed)
    return payload


def _pb_data(raw, *, write=False):
    try:
        response = Message(raw)
        error = response.child(1)
        code, message = error.number(1), error.string(2) + " " + error.string(3)
        if write:
            if _is_risk(code, message):
                raise RiskError(code, message)
            if response.has_message(2):
                data = response.child(2)
                _reply_risk(data, code, message)
                if code and not message.strip():
                    message = " ".join(data.string(i) for i in (5, 6, 18))
        _check_error(code, message)
        if not response.has_message(2):
            raise ProtocolError("贴吧 protobuf 响应缺少数据结构")
        return response.child(2)
    except WireError:
        raise ProtocolError("贴吧返回了不完整的 protobuf") from None


def _reply_risk(data, code=0, message=""):
    info = data.child(14)
    anti = data.child(17)
    if (_number(info.string(3)) or info.string(3).lower() == "true" or info.string(4)
            or info.string(12) or info.has_message(13) or data.child(15).number(8)
            or anti.string(1) or anti.string(2) or anti.has_message(4)):
        raise RiskError(code, message.strip() or "需要验证码")
    warning = " ".join((data.string(5), data.string(6), data.string(18)))
    if _is_risk(code, warning):
        raise RiskError(code, message.strip() or warning)
    if _AUTH_TEXT.search(warning):
        raise AuthError(code, message.strip() or warning)


def _new_session():
    return aiohttp.ClientSession(trust_env=False, cookie_jar=aiohttp.DummyCookieJar(),
                                 headers={"User-Agent": UA})


def _form_rejection_document(document, status):
    error = _dict(document.get("error"))
    code_names = {"no", "err_code", "error_code", "errno"}
    message_names = {"error_msg", "errmsg", "msg"}
    if (set(document) - (code_names | message_names | {"error", "data"})
            or set(error) - (code_names | message_names) or document.get("data")):
        return False
    codes = [mapping[key] for mapping in (document, error) for key in code_names if key in mapping]
    return bool(codes) and all(str(code) == str(status) for code in codes)


def _check_http_rejection(content, status, allow_form_fallback):
    form_status = allow_form_fallback and status in (405, 415)
    clean = content.strip()
    if clean.startswith(b"{"):
        try:
            _json_data(content)
        except (AuthError, RiskError):
            raise
        except ProtocolError:
            pass
        except ApiError as error:
            if form_status and error.code == status and _form_rejection_document(_json_object(content), status):
                raise UnsupportedFormat(status) from None
            if 400 <= status < 500 and status not in (405, 415):
                raise
    elif clean:
        if form_status and clean.lower() == {405: b"method not allowed", 415: b"unsupported media type"}[status]:
            raise UnsupportedFormat(status)
        try:
            _pb_data(content, write=allow_form_fallback)
        except (AuthError, RiskError):
            raise
        except ApiError:
            if 400 <= status < 500 and status not in (405, 415):
                raise
        except (ProtocolError, WireError):
            pass
    raise ProtocolError("贴吧返回了异常 HTTP 状态")


def _challenge_page(content):
    page = content.decode("utf-8-sig", errors="replace")
    page = re.sub(r"(?s)<!--.*?-->", "", page)
    if re.search(r"""(?is)(?:<meta\b[^>]*?\burl\s*=\s*|<script\b[^>]*>(?:(?!</script>).)*?"""
                 r"""\blocation(?:\.href\s*=|\s*=|\.(?:replace|assign)\s*\()\s*)"""
                 r"""['"]?[^'"\s<>]*?(?:wappass|captcha|/vcode)\b""", page):
        return True
    page = re.sub(r"(?is)<(script|style|footer)\b[^>]*>.*?</\1\s*>", "", page)
    if re.search(r"""(?i)<title[^>]*>\s*(?:百度)?(?:安全验证|验证码|访问受限)\s*</title>|"""
                 r"""<div\b[^>]*\bid\s*=\s*['"]?(?:captcha|vcode|security-check)(?:['"\s>])|"""
                 r"""<(?:form|input|iframe)\b[^>]*\b(?:action|src|id|name)\s*=\s*['"]?[^'"\s>]*(?:captcha|wappass|vcode)""", page):
        return True
    text = re.sub(r"\s+", "", html.unescape(re.sub(r"<[^>]+>", "", page)))
    return len(text) <= 512 and bool(re.fullmatch(
        r"(?:百度|请完成|请输入|请进行)?(?:安全验证|验证码|captcha|访问受限|过于频繁|操作频繁|太频繁|频率限制|toomanyrequests|已被(?:封禁|禁言))[！!。]?", text, re.I))


def _response_body(content, status, location, allow_form_fallback):
    if status in (401, 403, 429):
        error_type = AuthError if status == 401 else RiskError
        try:
            if content.lstrip().startswith(b"{"):
                _json_data(content)
            elif content and not content.lstrip().startswith(b"<"):
                _pb_data(content, write=allow_form_fallback)
        except ApiError as error:
            raise error_type(status, error.errmsg) from None
        except (ProtocolError, WireError):
            raise error_type(status, "请求受到限制") from None
        raise error_type(status, "登录状态失效" if status == 401 else "请求受到限制")
    if (300 <= status < 400 and re.search(
            r"(?i)(?:^|[./])(?:wappass|passport|captcha|vcode|sec|security|login|verify)(?:[./?#_-]|$)",
            unquote(location).split("?")[0])):
        raise RiskError(status, "跳转安全验证或登录")
    if content.lstrip().startswith((b"<", b"\xef\xbb\xbf<")) and _challenge_page(content):
        raise RiskError(status, "百度安全验证")
    if status != 200:
        _check_http_rejection(content, status, allow_form_fallback)
    return content


async def _raw_request(session, method, url, *, allow_form_fallback=False, **kwargs):
    status = None

    async def run():
        nonlocal status
        async with session.request(method, url, allow_redirects=False, **kwargs) as response:
            status = response.status
            if status in (403, 429):
                raise RiskError(status)
            raw = bytearray()
            async for chunk in response.content.iter_chunked(65536):
                raw.extend(chunk)
                if len(raw) > _BODY_LIMIT:
                    raise ProtocolError("贴吧响应超出长度限制")
            return await asyncio.to_thread(
                _response_body, bytes(raw), response.status, response.headers.get("Location", ""), allow_form_fallback,
            )

    try:
        return await asyncio.wait_for(run(), 15.0)
    except Exception as error:
        error.http_status = status or "unknown"
        logger.warning("Tieba HTTP status=%s reason=%s", error.http_status, type(error).__name__)
        if not isinstance(error, aiohttp.ClientError):
            raise
        # Client exceptions may carry an entire request URL or header collection.
        failure = ProtocolError("贴吧请求未完成")
        failure.http_status = error.http_status
        failure.transport_error = type(error).__name__
        raise failure from None


def _reply_notice(*, tid, source, quote, is_sub, stamp, bar, text, source_user,
                  quote_user, thread_user=None, kind="replyme"):
    thread_user = thread_user or {}
    return dict(kind=kind, tid=tid, pid="" if is_sub else source, spid=source if is_sub else "",
                target_pid=quote, target_spid="", timestamp=stamp, bar=bar, text=text,
                target_uid=quote_user.get("uid", ""), target_portrait=quote_user.get("portrait", ""),
                _thread_uid=thread_user.get("uid", ""), _thread_portrait=thread_user.get("portrait", ""),
                **source_user)


HOBBIES = {
    "游戏": ("单机游戏", "桌游", "网络游戏", "手机游戏", "游戏综合"),
    "动漫": ("国产动漫", "日本动漫", "动漫周边", "动漫综合"),
    "生活": ("美食", "宠物", "旅游", "园艺"),
    "兴趣": ("摄影", "绘画", "手工", "模型", "钓鱼", "音乐"),
    "体育": ("羽毛球", "乒乓球", "骑行", "跑步"),
    "科技": ("数码", "电脑", "编程"),
}


@dataclass(frozen=True)
class ForumInfo:
    fid: str
    name: str
    member_count: int
    post_count: int
    first_class: str
    second_class: str
    intro: str

    @classmethod
    def parse(cls, forum):
        intro = forum.string(8) or forum.string(7)
        if not intro.isprintable() or "�" in intro or "://" in intro:
            intro = ""
        return cls(_id(forum.number(1)), forum.string(2), forum.number(9), forum.number(11),
                   forum.string(3), forum.string(4), intro[:200])


class _Directory(HTMLParser):
    def __init__(self):
        super().__init__()
        self.categories = set()
        self.names = set()
        self._capture_name = False
        self._buf = []

    def handle_starttag(self, tag, attrs):
        attr_map = dict(attrs)
        for key_name in ("data-fname", "data-forum-name", "data-kw"):
            if raw_name := _text(attr_map.get(key_name)):
                self.names.add(raw_name[:-1].strip() if len(raw_name) > 1 and raw_name.endswith("吧") else raw_name)
        cls = attr_map.get("class") or ""
        if tag in ("p", "span", "div", "a", "h3", "h4") and re.search(r"\bba_name\b|\bforum[-_]?name\b", cls):
            self._capture_name = True
            self._buf = []
        if tag != "a":
            return
        url = urlsplit(attr_map.get("href") or "")
        if url.netloc and url.hostname != "tieba.baidu.com":
            return
        query = parse_qs(url.query)
        if any("\ufffd" in value for group in query.values() for value in group):
            query = parse_qs(url.query, encoding="gb18030")

        def value(key):
            return query.get(key, [""])[0].strip()

        if url.path.rstrip("/").split("/")[-1] == "forumpark":
            self.categories.add((value("pcn"), value("cn")))
        elif url.path.rstrip("/") == "/f" and value("kw"):
            self.names.add(value("kw"))

    def handle_data(self, data):
        if self._capture_name and data:
            self._buf.append(data)

    def handle_endtag(self, tag):
        if self._capture_name:
            text = _text("".join(self._buf))
            if text and not any(ch in text for ch in "<>{}[]\"'"):
                cleaned = text[:-1].strip() if len(text) > 1 and text.endswith("吧") else text
                if cleaned:
                    self.names.add(cleaned)
            self._capture_name = False
            self._buf = []


_INLINE_FORUM_JSON_RE = re.compile(
    r"""(?:"(?:forum_name|forumName|fname|ba_name)"|'(?:forum_name|forumName|fname|ba_name)')\s*:\s*(?:"((?:\\u[0-9a-fA-F]{4}|[^"\\\r\n]){1,60})"|'((?:\\u[0-9a-fA-F]{4}|[^'\\\r\n]){1,60})')"""
)
_INLINE_KW_URL_RE = re.compile(
    r"""(?:https?:)?(?://tieba\.baidu\.com)?/f/?\?[^"'<>\s\\]{0,200}?\bkw=([^&"'<>\s#\\]+)"""
)
_INLINE_PARK_URL_RE = re.compile(
    r"""forumpark\?([^"'<>\s\\]{1,240})"""
)


def _decode_inline_str(raw_token):
    try:
        return json.loads('"' + raw_token.replace('"', '\\"') + '"').strip()
    except ValueError:
        return raw_token.strip()


def _decode_kw(raw_kw):
    val = unquote(html.unescape(raw_kw)).strip()
    if "\ufffd" in val:
        val = unquote(html.unescape(raw_kw), encoding="gb18030").strip()
    return val


def _directory(raw, kind):
    try:
        text = raw.decode("utf-8-sig")
    except UnicodeDecodeError:
        text = raw.decode("gb18030")
    page = _Directory()
    topics = []

    def visit(node):
        if isinstance(node, list):
            for item in node:
                visit(item)
        elif isinstance(node, dict):
            if kind == "classes":
                page.categories.add((_text(node.get("pcn")), _text(node.get("cn"))))
            if kind == "hot":
                title = _text(node.get("topic_name") or node.get("topicName") or node.get("title"))
                keyword = _text(node.get("keyword") or node.get("topic_keyword"))
                if title or keyword:
                    topics.append((title[:100], keyword[:40]))
            if name := _text(node.get("forum_name") or node.get("forumName") or node.get("fname") or node.get("ba_name")):
                page.names.add(name[:-1] if len(name) > 1 and name.endswith("吧") else name)
            for name in _list(node.get("forum_list") or node.get("forumList")):
                linked = _text(name.get("name") or name.get("forum_name") or name.get("fname")) if isinstance(name, dict) else _text(name)
                if linked:
                    page.names.add(linked[:-1] if len(linked) > 1 and linked.endswith("吧") else linked)
            for value in node.values():
                visit(value)
        elif isinstance(node, str) and "<a" in node:
            page.feed(node)

    if text.lstrip().startswith(("{", "[")):
        visit(json.loads(text))
    else:
        page.feed(text)
        # 兼容现行 forumpark / forumclass 页面内联脚本 JSON 与转义链接
        for m in _INLINE_FORUM_JSON_RE.finditer(text):
            decoded = _decode_inline_str(m.group(1) or m.group(2) or "")
            if decoded:
                page.names.add(decoded[:-1] if len(decoded) > 1 and decoded.endswith("吧") else decoded)
        for raw_kw in _INLINE_KW_URL_RE.findall(text):
            if kw := _decode_kw(raw_kw):
                page.names.add(kw)
        if kind == "classes":
            for raw_q in _INLINE_PARK_URL_RE.findall(text):
                q = parse_qs(html.unescape(raw_q))
                if any("\ufffd" in v for grp in q.values() for v in grp):
                    q = parse_qs(html.unescape(raw_q), encoding="gb18030")
                pcn = (q.get("pcn") or [""])[0].strip()
                cn = (q.get("cn") or [""])[0].strip()
                if pcn and cn:
                    page.categories.add((pcn, cn))
    if kind == "classes":
        result = sorted((p, c) for p, c in page.categories if c in HOBBIES.get(p, ()))
    else:
        result = sorted(n for n in page.names if n)
    if not result and not topics:
        raise ProtocolError("empty directory")
    return (result, topics) if kind == "hot" else result


async def public_directory(kind, category=None):
    paths = {"classes": "/f/index/forumclass", "park": "/f/index/forumpark",
             "hot": "/hottopic/browse/topicList"}
    if kind not in paths:
        raise ValueError("invalid directory")
    params = {}
    if kind == "park":
        p, c = category
        if c not in HOBBIES.get(p, ()):
            raise ValueError("invalid public category")
        params = {"pcn": p, "cn": c}
    raw = None
    try:
        async with asyncio.timeout(6):
            raw = await _raw_request(anonymous_session({"User-Agent": WEB_UA}), "GET",
                                     WEB_REFERER_ORIGIN + paths[kind], params=params)
            return await asyncio.to_thread(_directory, raw, kind)
    except Exception as exc:
        logger.warning("Tieba public %s status=%s reason=%s", kind,
                       200 if raw is not None else getattr(exc, "http_status", "unknown"), type(exc).__name__)
    return ([], []) if kind == "hot" else []


def read_only_bars(config):
    names = config.get("READ_ONLY_BARS") or ()
    if isinstance(names, str):
        names = [names]
    return tuple(dict.fromkeys(key for name in names if isinstance(name, str)
                               for part in re.split(r"[,，、\r\n]", name) if (key := bar_key(part))))


def is_read_only_bar(bar, config):
    return bar_key(bar) in read_only_bars(config)


class TiebaClient:
    def __init__(self, cuid, credentials, config=None):
        self.config = config
        self.cuid = cuid
        self.credentials = credentials
        self._fids = {}
        self._canonical = {}
        self._restricted_fids = set()
        self.roam_read_only = None
        self._policy = read_only_bars(config or {})
        self._session = None
        self._tbs = {}

    async def close(self):
        if self._session is not None:
            await self._session.close()
            self._session = None

    def _connection(self):
        if self._session is None:
            self._session = _new_session()
        return self._session

    def _cookies(self):
        return {key: self.credentials[key] for key in ("BDUSS", "STOKEN")
                if self.credentials.get(key)}

    def _common(self, *, anonymous=False, tbs=""):
        values = {1: 2, 2: VERSION}
        if not anonymous:
            values.update({7: self.cuid, 10: self.credentials.get("BDUSS", ""),
                           11: tbs, 30: self.credentials.get("STOKEN", "")})
        return b"".join(field(n, v) for n, v in values.items() if v)

    async def _json(self, method, url, *, already_signed=False, web_only_cookie=False, **kwargs):
        cookies = self._cookies()
        if web_only_cookie:
            cookies.pop("STOKEN", None)
        raw = await _raw_request(self._connection(), method, url, cookies=cookies, **kwargs)
        return await asyncio.to_thread(_json_data, raw, already_signed=already_signed)

    async def _form(self, path, *, already_signed=False, allow_form_fallback=False, **fields):
        data = dict(_client_type="2", _client_version=VERSION, cuid=self.cuid,
                    BDUSS=self.credentials.get("BDUSS", ""), **fields)
        if stoken := self.credentials.get("STOKEN"):
            data["stoken"] = stoken
        data["sign"] = app_sign(data)
        options = {"allow_form_fallback": True} if allow_form_fallback else {}
        return await self._json("POST", APP + path, data=data, already_signed=already_signed, **options)

    async def _pb(self, endpoint, body, *, session=None, allow_form_fallback=False):
        form = aiohttp.FormData()
        form.add_field("data", body, filename="file", content_type="application/octet-stream")
        request = {}
        if session is None:
            session = self._connection()
            request["cookies"] = self._cookies()
        raw = await _raw_request(session, "POST", APP + endpoint, data=form,
                                 headers={"x_bd_data_type": "protobuf", "User-Agent": UA},
                                 allow_form_fallback=allow_form_fallback, **request)
        try:
            return await asyncio.to_thread(self._decode_pb, raw, allow_form_fallback)
        except Exception as exc:
            logger.warning("Tieba page status=200 reason=%s", type(exc).__name__)
            raise

    @staticmethod
    def _decode_pb(raw, write):
        if raw.lstrip().startswith(b"{"):
            _json_data(raw)
            raise ProtocolError("贴吧未返回预期的 protobuf 响应")
        return _pb_data(raw, write=write)

    async def tbs(self, *, refresh=False, web=False):
        auth_key = self.credentials.get("BDUSS")
        if not auth_key:
            raise AuthError()
        now = time.monotonic()
        cached = self._tbs.get(web)
        if cached and cached[0] == auth_key and cached[1] > now and not refresh:
            return cached[2]
        headers = {"User-Agent": WEB_UA, "Origin": WEB_REFERER_ORIGIN,
                   "Referer": WEB_REFERER_ORIGIN + "/"} if web else None
        payload = await self._json("GET", WEB + "/dc/common/tbs", web_only_cookie=web, headers=headers)
        if str(payload.get("is_login")) == "0":
            self._tbs.pop(web, None)
            raise AuthError()
        if str(payload.get("is_login")) != "1" or not (token := _text(payload.get("tbs"))):
            raise ProtocolError("贴吧接口缺少登录状态")
        self._tbs[web] = (auth_key, now + 600, token)
        return token

    async def _read_with_stoken_fallback(self, fetch):
        bduss = self.credentials.get("BDUSS")
        stoken = self.credentials.get("STOKEN")
        try:
            return await fetch()
        except AuthError:
            if not bduss or not stoken or self.credentials.get("BDUSS") != bduss:
                raise
            if self.credentials.get("STOKEN") == stoken:
                raw = await _raw_request(self._connection(), "GET", WEB + "/dc/common/tbs",
                                         cookies={"BDUSS": bduss})
                if str(_json_data(raw).get("is_login")) != "1":
                    raise
                if self.credentials.get("BDUSS") != bduss:
                    raise
                if self.credentials.get("STOKEN") == stoken:
                    self.credentials["STOKEN"] = ""
            if self.credentials.get("STOKEN"):
                raise
        return await fetch()

    async def whoami(self):
        return await self._read_with_stoken_fallback(self._whoami)

    async def _whoami(self):
        await self.tbs(refresh=True)
        result = await self._json("GET", WEB + "/mo/q/newmoindex", params={"need_user": "1"})
        data = _dict(result.get("data"))
        user = _identity_json(data)
        nested = _identity_json(data.get("user"))
        if nested["uid"] and not user["uid"]:
            user, nested = nested, user
        return {**{key: value or nested[key] for key, value in user.items()}, "tbs_login": True}

    async def profile(self, account):
        if not account.get("portrait"):
            return {}
        result = await self._json("GET", "https://tieba.baidu.com/home/get/panel",
                                  params={"id": account["portrait"], "un": account.get("name", "")})
        data = _dict(result.get("data"))
        raw_count = str(data.get("post_num") or "0")
        count = (_number(raw_count) if not re.fullmatch(r"\d+(?:\.\d+)?万", raw_count)
                 else int(float(raw_count[:-1]) * 10000))
        return {"tb_age": str(data.get("tb_age") or ""), "post_num": count}

    async def followed_bars(self):
        return await self._read_with_stoken_fallback(self._followed_bars)

    async def _followed_bars(self):
        bars = {}
        for page in range(1, 6):
            result = await self._form("/c/f/forum/like", friend_uid="0", page_no=str(page), page_size="200")
            listing = _dict(result.get("forum_list"))
            rows = _list(listing.get("non-gconforum")) + _list(listing.get("gconforum"))
            for row in map(_dict, rows):
                name = _text(row.get("name"))
                if name and name not in bars:
                    bars[name] = dict(name=name, fid=_id(row.get("id")), level_id=_number(row.get("level_id")),
                                      level_name=_text(row.get("level_name")), cur_score=_number(row.get("cur_score")),
                                      levelup_score=_number(row.get("levelup_score")))
            if not _number(result.get("has_more")) or not rows:
                break
        return list(bars.values())

    async def threads(self, bar, *, page=1, sort_type=0, stats=None):
        return await self._threads(bar, rules=False, page=page, sort_type=sort_type, stats=stats)

    async def pinned_rule_threads(self, bar):
        return sorted(await self._threads(bar, rules=True, sort_type=0), key=lambda item: rule_priority(item['title'], bar))

    async def public_forum(self, bar):
        return await self._threads(bar, rules=None, sort_type=0, anonymous=True)

    async def public_posts(self, tid, *, rules=False):
        posts, page, declared = await self._page(tid, session=anonymous_session(), include_title=True)
        if declared != tid or not posts or posts[0].get("floor") != 1:
            raise ProtocolError("incomplete public thread")
        pages, total = page.number(5), page.number(4)
        max_pages = 3
        if pages < 1 or page.number(3) not in (0, 1) or page.number(7):
            return posts, False
        seen_pids = {post["pid"] for post in posts if post.get("pid")}
        page_drift = False
        for number in range(2, min(pages, max_pages) + 1):
            extra, page, declared = await self._page(tid, session=anonymous_session(), page=number)
            if not extra or declared != tid or page.number(3) != number:
                page_drift = True
                break
            for post in extra:
                pid = post.get("pid")
                if pid and pid not in seen_pids:
                    seen_pids.add(pid)
                    posts.append(post)
        # 允许普通水友删楼（不要求 total == len(posts)），但翻页截断/仍有下一页/漂移均视为未完整核验
        complete = (
            bool(posts and posts[0].get("floor") == 1)
            and not page_drift
            and pages <= max_pages
            and page.number(5) <= max_pages
            and not page.number(6)
        )
        return posts, complete

    async def _threads(self, bar, *, rules, sort_type, page=1, stats=None, anonymous=False):
        # Explicit default sort returns the complete sticky list.
        request = field(1, field(1, bar) + field(2, 24) + field(3, 29)
                        + (field(15, page) if page > 1 else b"") + field(39, self._common(anonymous=anonymous)) + field(47, sort_type))
        data = await self._pb("/c/f/frs/page?cmd=301001", request,
                              **({"session": anonymous_session()} if anonymous else {}))
        forum = data.child(2)
        canonical, fid = forum.string(2), _id(forum.number(1))
        self._sync_policy()
        if self.config is not None:
            if fid and (bar_key(bar) in self._policy or bar_key(canonical) in self._policy):
                self._restricted_fids.add(fid)
            if fid and bar_key(canonical):
                for name in (bar, canonical):
                    self._fids[name] = fid
                    self._canonical[name] = canonical
            else:
                self._fids.pop(bar, None)
                self._canonical.pop(bar, None)
            if not anonymous and (not fid or not bar_key(canonical) or self.is_restricted(bar)):
                if rules:
                    raise (ProtocolError("贴吧未返回完整吧信息") if not fid or not bar_key(canonical)
                           else ApiError(errmsg="只逛不发"))
                return []
        elif rules and (not fid or not bar_key(canonical)):
            raise ProtocolError("贴吧未返回完整吧信息")
        canonical = canonical or bar
        users = _users(data, 17)
        result = []
        # New FRS pages can carry only page_data.feed_list, without thread_list.
        if not data.has_message(7):
            valid_threads = 0
            corrupted = 0
            try:
                raw_cards = data.child(126)._fields.get((2, 2), ())
            except WireError as exc:
                logger.warning("Tieba _threads corrupted feed container bar=%s err=%s", canonical, type(exc).__name__)
                raise ProtocolError("贴吧页面帖子列表损坏") from None
            for raw_card in raw_cards:
                try:
                    card = Message(raw_card)
                    if card.string(1) != "feed":
                        continue
                    if stats is not None:
                        stats['raw'] += 1
                    feed = card.child(2)
                    info = {}
                    for raw_kv in feed._fields.get((5, 2), ()):
                        kv = Message(raw_kv)
                        info[kv.string(1)] = kv.string(2)
                    tid = _id(info.get("thread_id"))
                    if not tid or _number(info.get("is_ad")) or _number(info.get("is_live")):
                        continue
                    if info.get("forum_id") and info["forum_id"] != str(forum.number(1)):
                        continue
                    title = info.get("title", "")
                    if not title.strip() and not info.get("user_id"):
                        continue
                    valid_threads += 1
                    pinned = bool(_number(info.get("is_top")))
                    if rules is not None and bool(pinned and _RULE_TITLE.search(title)) != rules:
                        continue
                    uid = _number(_id(info.get("user_id")))
                    author = _select_user(Message(b""), users, uid)
                    replies = _number(info.get("reply_num"))
                    for part in feed.children(1):
                        if part.string(1) == "feed_head" and not author["name"]:
                            author["name"] = part.child(5).child(2).child(3).string(1)
                        elif part.string(1) == "feed_social" and not info.get("reply_num"):
                            replies = part.child(8).number(2)
                    last_time = (
                        _number(info.get("last_time"))
                        or _number(info.get("last_time_int"))
                        or _number(info.get("create_time"))
                        or _number(info.get("time"))
                    )
                    result.append(dict(tid=tid, bar=canonical, title=title, text="", images=[],
                                       first_pid=_id(info.get("first_post_id")), pinned=pinned,
                                       reply_count=replies,
                                       last_time=last_time,
                                       **author))
                except (WireError, ValueError, TypeError, KeyError, AttributeError) as exc:
                    corrupted += 1
                    logger.warning("Tieba _threads skipped corrupted feed card bar=%s err=%s", canonical, type(exc).__name__)
            if rules and (not valid_threads or corrupted > 0):
                raise ProtocolError("贴吧置顶主题列表含损坏卡片，拒绝返回空吧规")
            if rules is None and corrupted > 0:
                raise ProtocolError("贴吧页面帖子卡片含损坏项，拒绝用于吧规认证")
            return (ForumInfo.parse(forum), result) if anonymous else result
        valid_threads = 0
        corrupted = 0
        for raw_item in data._fields.get((7, 2), ()):
            try:
                item = Message(raw_item)
                if stats is not None:
                    stats['raw'] += 1
                tid = _id(item.number(1))
                if not tid or item.number(59) or item.number(181) or item.number(198):
                    continue
                valid_threads += 1
                title = item.string(3)
                pinned = bool(item.number(9))
                if rules is not None and bool(pinned and _RULE_TITLE.search(title)) != rules:
                    continue
                text, images = _message_text(item.children(142))
                result.append(dict(tid=tid, bar=canonical, title=title, text=text, images=images,
                                   first_pid=_id(item.number(40)), reply_count=item.number(4), pinned=pinned,
                                   last_time=item.number(7),
                                   **_select_user(item.child(18), users, item.number(56))))
            except (WireError, ValueError, TypeError, KeyError, AttributeError) as exc:
                corrupted += 1
                logger.warning("Tieba _threads skipped corrupted thread card bar=%s err=%s", canonical, type(exc).__name__)
        if rules and (not valid_threads or corrupted > 0):
            raise ProtocolError("贴吧置顶主题列表含损坏卡片，拒绝返回空吧规")
        if rules is None and corrupted > 0:
            raise ProtocolError("贴吧页面帖子卡片含损坏项，拒绝用于吧规认证")
        return (ForumInfo.parse(forum), result) if anonymous else result

    async def _page(self, tid, *, sort=0, pid="", session=None, page=1, include_title=False, all_images=False):
        body = (field(25, self._common(anonymous=session is not None)) + field(4, _id_number(tid))
                + field(6, sort) + field(13, 30) + field(74, 1))
        body += field(7, _id_number(pid)) if pid else field(18, page)
        data = await self._pb("/c/f/pb/page?cmd=302001", field(1, body), session=session)
        return await asyncio.to_thread(self._parse_page, data, tid, include_title, all_images)

    @staticmethod
    def _parse_page(data, tid, include_title, all_images):
        declared_tid = _id(data.child(8).number(1))
        if declared_tid and declared_tid != tid:
            raise ProtocolError("贴吧返回了其他主题")
        users = _users(data, 13)
        posts = [item for message in data.children(6) if (item := _post(message, users, all_images=all_images))["pid"]]
        title = data.child(8).string(3)
        if title:
            for post in posts:
                if post["floor"] == 1:
                    post["_thread_title"] = title
        if include_title:
            for post in posts:
                post["title"] = title
        return posts, data.child(3), declared_tid

    async def posts(self, tid, sort=0, *, all_images=False):
        if not self.cuid and not self._cookies():
            posts, _, _ = await self._page(tid, sort=1 if sort else 0, session=anonymous_session(),
                                           include_title=True, all_images=all_images)
        else:
            posts, _, _ = await self._page(tid, sort=1 if sort else 0, all_images=all_images)
        if sort:
            return sorted(posts, key=lambda post: post["like_count"], reverse=True)
        return sorted(posts, key=lambda post: post["floor"] or float("inf"))

    async def _floor_page(self, tid, pid="", spid="", *, session=None, page=1):
        body = (field(1, _id_number(tid)) + field(4, page)
                + field(9, self._common(anonymous=session is not None)))
        body += field(3, _id_number(spid)) if spid else field(2, _id_number(pid))
        data = await self._pb("/c/f/pb/floor?cmd=302002", field(1, body), session=session)
        return await asyncio.to_thread(self._parse_floor, data, tid)

    @staticmethod
    def _parse_floor(data, tid):
        declared_tid = _id(data.child(5).number(1))
        if declared_tid and declared_tid != tid:
            raise ProtocolError("贴吧返回了其他主题")
        parent = _post(data.child(3))
        comments = [item for message in data.children(4) if (item := _post(message, sub=True))["pid"]]
        return parent, comments, data.child(1)

    async def floor(self, tid, pid):
        parent, comments, _ = await self._floor_page(tid, pid)
        if parent["pid"] != pid:
            raise ProtocolError("贴吧返回了其他楼层")
        return comments

    async def floor_previews(self, tid, posts):
        async def preview(pid):
            try:
                return await asyncio.wait_for(self.floor(tid, pid), timeout=3)
            except Exception:
                return []

        candidates = sorted(
            (post for post in posts if post.get("sub_count") and not post.get("sub")),
            key=lambda post: (post.get("like_count") or 0, post["sub_count"]), reverse=True,
        )[:2]
        pids = [post["pid"] for post in candidates]
        return dict(zip(pids, await asyncio.gather(*(preview(pid) for pid in pids))))

    async def _reply_notices(self):
        body = field(1, field(1, 1) + field(3, self._common()))
        replies = await self._pb("/c/u/feed/replyme?cmd=303007", body)
        result = []
        for item in replies.children(2):
            if not (tid := _id(item.number(1))) or not (source := _id(item.number(2))):
                continue
            parts = list(item.children(28))
            text, images = _message_text(parts[-1].children(1)) if parts else ("", [])
            result.append(_reply_notice(tid=tid, source=source, quote=_id(item.number(14)),
                          is_sub=bool(item.number(7)), stamp=item.number(3), bar=item.string(5),
                          text=text or item.string(6), source_user=_identity_pb(item.child(9)),
                          quote_user=_identity_pb(item.child(15)), thread_user=_identity_pb(item.child(25))))
            result[-1]["images"] = images
            result[-1]["title"] = item.string(4)
        return result

    async def _at_notices(self):
        mentions = await self._form("/c/u/feed/atme", pn="1")
        result = []
        for item in _list(mentions.get("at_list") or _dict(mentions.get("data")).get("at_list")):
            item = _dict(item)
            flag = str(item.get("is_floor", ""))
            tid, source = _id(item.get("thread_id")), _id(item.get("post_id"))
            if flag not in {"0", "1"} or not tid or not source:
                continue
            content = item.get("content")
            text, images = _message_text(content) if isinstance(content, list) else (_text(content), [])
            result.append(_reply_notice(kind="atme", tid=tid, source=source, quote="",
                          is_sub=flag == "1", stamp=_number(item.get("time")), bar=_text(item.get("fname")),
                          text=text, source_user=_identity_json(item.get("replyer")), quote_user={}))
            result[-1].update(images=images, title=_text(item.get("title")))
        return result

    async def notifications(self):
        result, failures = [], []
        for fetch in (self._reply_notices, self._at_notices):
            try:
                result.extend(await self._read_with_stoken_fallback(fetch))
            except AuthError:
                raise
            except (ApiError, ProtocolError, WireError, TimeoutError) as error:
                failures.append(error)
        if len(failures) == 2:
            raise failures[0]
        return sorted(result, key=lambda item: item["timestamp"], reverse=True)

    async def resolve_notification(self, item):
        if item["kind"] == "atme":
            return item
        tid, spid, quote = item["tid"], item["spid"], item["target_pid"]
        quoted_child = ""
        parent_uid = ""
        incoming_pid = item["pid"]
        if spid:
            parent, comments, _ = await self._floor_page(tid, spid=spid)
            incoming_pid = parent["pid"]
            parent_uid = parent.get("uid", "")
            source = _find_post(comments, spid)
            if not incoming_pid or source is None or not quote or quote == spid:
                raise ApiError()
            if item["uid"] and source["uid"] and item["uid"] != source["uid"]:
                raise ApiError()
            item = {**item, "parent_uid": parent["uid"], "parent_portrait": parent["portrait"],
                    **{key: source[key] or item.get(key, "") for key in ("uid", "portrait", "name")}}
            target = parent
            if quote != incoming_pid:
                quoted_child = quote
                target = _find_post(comments, quote)
                if target is None:
                    quote_parent, quote_comments, _ = await self._floor_page(tid, spid=quote)
                    if quote_parent["pid"] != incoming_pid:
                        raise ApiError()
                    target = _find_post(quote_comments, quote)
        elif quote:
            posts, _, _ = await self._page(tid, pid=quote)
            target = _find_post(posts, quote)
        else:
            target = next((post for post in await self.posts(tid) if post["floor"] == 1), None)
            item = {**item, "target_uid": item.get("_thread_uid", ""),
                    "target_portrait": item.get("_thread_portrait", "")}
        if target is None:
            raise ApiError()
        if (item["target_uid"] and target["uid"] and
                item["target_uid"] not in (target["uid"], parent_uid)):
            raise ApiError()
        return {**item, "pid": incoming_pid, "target_pid": incoming_pid if quoted_child else target["pid"],
                "target_spid": quoted_child, "_quoted_text": target.get("text", ""),
                "target_uid": target["uid"] or item["target_uid"],
                "target_portrait": target["portrait"] or item["target_portrait"]}

    def _sync_policy(self):
        policy = read_only_bars(self.config or {})
        if policy != self._policy:
            self._policy = policy
            self._fids.clear()
            self._canonical.clear()
            self._restricted_fids.clear()

    def is_restricted(self, bar):
        self._sync_policy()
        return (bar_key(bar) in self._policy or bar_key(self._canonical.get(bar)) in self._policy
                or self._fids.get(bar) in self._restricted_fids)

    def _guard_write(self, bar, *, fid=None):
        # Recheck after awaits. A prepared token never establishes forum identity.
        if (self.config is None or not bar_key(bar) or self.is_restricted(bar)
                or (self.roam_read_only and (self.roam_read_only(bar, self._fids.get(bar))
                                             or self.roam_read_only(self._canonical.get(bar))))
                or (fid is not None and (not fid or fid != self._fids.get(bar) or not self._canonical.get(bar)))):
            logger.warning("Tieba 写入已拒绝（只逛不发或未绑定目标）")
            raise ApiError(errmsg="只逛不发或未绑定目标")

    async def _write_fid(self, bar):
        self._guard_write(bar)
        if bar not in self._canonical:
            await self.threads(bar)
        fid = _id(self._fids.get(bar))
        self._guard_write(bar, fid=fid)
        return fid

    async def agree(self, tid, pid=None, *, bar, is_comment=False, token):
        await self._write_fid(bar)
        tid = str(_id_number(tid))
        pid = str(_id_number(pid)) if pid not in (None, '', 0, '0') else '0'
        obj_type = '3' if pid == '0' else '2' if is_comment else '1'
        result = await self._form("/c/c/agree/opAgree", thread_id=tid, post_id=pid,
                                  obj_type=obj_type, content_type=obj_type, tbs=token,
                                  agree_type="2", op_type="0")
        if 0 not in _json_codes(result):
            raise ProtocolError("贴吧未确认点赞成功")

    async def sign(self, bar, *, can_write=None):
        fid = await self._write_fid(bar)
        token = await self.tbs()
        fields = dict(kw=bar, fid=fid, tbs=token)
        try:
            self._guard_write(bar, fid=fid)
            if not await self._check_can_fallback(can_write):
                raise ApiError(errmsg="写入权限已撤销")
            payload = await self._form("/c/c/forum/sign", **fields, already_signed=True)
        except NotFollowingError:
            self._guard_write(bar, fid=fid)
            if not await self._check_can_fallback(can_write):
                raise ApiError(errmsg="写入权限已撤销")
            await self._form("/c/c/forum/like", **fields)
            self._guard_write(bar, fid=fid)
            if not await self._check_can_fallback(can_write):
                raise ApiError(errmsg="写入权限已撤销")
            payload = await self._form("/c/c/forum/sign", **fields, already_signed=True)
        codes = _json_codes(payload)
        if 160002 in codes:
            return {"ok": True, "already": True}
        if 0 not in codes:
            raise ProtocolError("贴吧未返回签到结果")
        return {"ok": True, "already": False}

    async def prepare_write(self, bar):
        self._guard_write(bar)
        if not self.credentials.get("BDUSS"):
            raise AuthError()
        fid = await self._write_fid(bar)
        token = await self.tbs(web=True)
        self._guard_write(bar, fid=fid)
        return token, fid

    async def upload_image(self, jpeg_bytes: bytes, *, bar, prepared=None):
        self._guard_write(bar)
        stage = "image_validate"
        try:
            width, height = jpeg_dimensions(jpeg_bytes)
            if prepared is None:
                raise ProtocolError("上传图片缺少吧信息")
            fid = _id(prepared[1])
            self._guard_write(bar, fid=fid)
            stage = "imgtbs"
            token_data = await self._json("GET", WEB + "/dc/common/imgtbs", web_only_cookie=True)
            token = _text(_dict(token_data.get("data")).get("tbs") or token_data.get("tbs"))
            if not token:
                raise ProtocolError("贴吧未返回图片上传凭证")
            form = aiohttp.FormData()
            form.add_field("file", jpeg_bytes, filename="draw.jpg", content_type="image/jpeg")
            stage = "image_upload"
            self._guard_write(bar, fid=fid)
            result = await self._json(
                "POST", "https://uploadphotos.baidu.com/upload/pic", data=form, web_only_cookie=True,
                params={"tbs": token, "fid": fid, "picWaterType": "1039999"},
                headers={"User-Agent": WEB_UA, "Origin": WEB_REFERER_ORIGIN,
                         "Referer": WEB_REFERER_ORIGIN + "/"})
            info = _dict(result.get("info"))
            pic_id = _text(info.get("pic_id_encode"))
            if not re.fullmatch(r"[A-Za-z0-9_-]{8,128}", pic_id):
                raise ProtocolError("贴吧未返回图片编号")
            uploaded_size = tuple(_number(info.get(key)) for key in ("fullpic_width", "fullpic_height"))
            if all(0 < size <= 1280 for size in uploaded_size):
                width, height = uploaded_size
        except Exception as error:
            error.stage = stage
            raise
        return dict(pic_id=pic_id, width=width, height=height)

    @staticmethod
    def _image_tag(info):
        if not info:
            return ''
        pic_id, width, height = (info.get(key) for key in ("pic_id", "width", "height"))
        if (not re.fullmatch(r"[A-Za-z0-9_-]{8,128}", str(pic_id)) or
                any(type(n) is not int or not 0 < n <= 1280 for n in (width, height))):
            return ''
        return f"#(pic,{pic_id},{width},{height})"

    @classmethod
    def _image_content(cls, content, info):
        tag = cls._image_tag(info)
        if not tag:
            return ''
        text = _web_content(content)["content"]
        return f"{text}\n{tag}"

    @staticmethod
    def _sub_reply_body(body, parent_pid, quote_id, name_show, reply_portrait):
        repostid = parent_pid
        parse_flag = None
        if parent_pid and quote_id and _id(quote_id) != _id(parent_pid):
            name = _reply_name(name_show)
            if name and not re.search(r"[<>&#＃]", name) and not _REPLY_MARKER.search(name):
                prefix = f"回复 {name} :"
                existing = re.match(rf"^\s*回复[ \t]+{re.escape(name)}[ \t]*[:：]", body)
                portrait = _portrait(reply_portrait)
                if re.fullmatch(r"[\w.-]+", portrait, re.ASCII) and not re.search(r"[\[\]]", name):
                    suffix = body[existing.end():] if existing else body
                    repostid = _id(quote_id)
                    parse_flag = "1"
                    body = f"回复 [showname portrait={portrait} use=reply]{name}[/showname] :{suffix}"
                elif not existing:
                    body = prefix + body
        return body, repostid, parse_flag

    @staticmethod
    async def _check_can_fallback(can_fallback):
        if not callable(can_fallback):
            return True
        allowed = can_fallback()
        if inspect.isawaitable(allowed):
            allowed = await allowed
        return bool(allowed)

    def _guard_fallback_write(self, bar, action, *, fid=None, can_fallback=None):
        self._guard_write(bar, fid=fid)
        if not self.credentials.get("BDUSS"):
            raise AuthError()
        if self.config.get("enabled") is not True or self.config.get(action) is not True:
            logger.warning("Tieba 回退纯文字被拒（开关已关闭 action=%s）", action)
            raise ApiError(errmsg="写入权限或开关已关闭")
        bars = self.config.get("BARS") or ()
        allowed = {bar_key(b) for b in bars if isinstance(b, str) and b.strip()}
        key = bar_key(bar)
        canonical_key = bar_key(self._canonical.get(bar))
        in_resident = bool((key and key in allowed) or (canonical_key and canonical_key in allowed))
        if action == "ENABLE_NEW_THREAD":
            if not in_resident:
                logger.warning("Tieba 发帖回退纯文字被拒（目标吧已移出常驻列表）")
                raise ApiError(errmsg="目标吧已移出常驻列表")
        elif not in_resident:
            blocked = {bar_key(b) for b in (self.config.get("ROAM_BLOCKED_BARS") or ()) if isinstance(b, str)}
            if (self.config.get("ENABLE_ROAM", False) is not True
                    or not allowed or key in blocked or (canonical_key and canonical_key in blocked)):
                logger.warning("Tieba 回帖回退纯文字被拒（漫游或常驻权限已撤销）")
                raise ApiError(errmsg="漫游或常驻权限已撤销")
        if callable(can_fallback) and not can_fallback():
            logger.warning("Tieba 回退纯文字被拒（调用方权限复核未通过）")
            raise ApiError(errmsg="写入权限已撤销")

    async def create_thread(self, bar, title, content, *, prepared=None, image_info=None,
                            require_image=False, can_fallback=None):
        self._guard_write(bar)
        token, fid = prepared if prepared is not None else await self.prepare_write(bar)
        fid = _id(fid)
        self._guard_write(bar, fid=fid)
        title = clean_outbound_emoticons(title)
        rich = self._image_content(content, image_info)
        if require_image and not rich:
            raise ProtocolError("贴吧无法构造配图主题")
        fallback_from_image = False
        if rich:
            try:
                payload = await self._form("/c/c/thread/add", kw=bar, fid=fid,
                                           tbs=image_info.get("_app_tbs") or token, title=title,
                                           content=rich, anonymous="0", allow_form_fallback=True)
            except UnsupportedFormat as error:
                if require_image:
                    raise
                logger.warning("Tieba Dive 配图主题表单被明确拒绝，改发纯文字（%s）", type(error).__name__)
                rich = ""
                fallback_from_image = True
        if not rich:
            if fallback_from_image:
                self._guard_fallback_write(bar, "ENABLE_NEW_THREAD", fid=fid)
                if not await self._check_can_fallback(can_fallback):
                    logger.warning("Tieba 回退纯文字被拒（调用方权限复核未通过）")
                    raise ApiError(errmsg="写入权限已撤销")
            else:
                self._guard_write(bar, fid=fid)
                if not await self._check_can_fallback(can_fallback):
                    raise ApiError(errmsg="写入权限已撤销")
            payload = await self._json(
                "POST", WEB + "/f/commit/thread/add", web_only_cookie=True,
                data=dict(ie="utf-8", kw=bar, fid=fid, tbs=token, title=title,
                          __type__="thread", **_web_content(content, rich=True)),
                headers={"User-Agent": WEB_UA, "Origin": WEB_REFERER_ORIGIN,
                         "Referer": f"{WEB_REFERER_ORIGIN}/f?kw={quote(bar)}"})
        if 0 not in _json_codes(payload):
            raise ProtocolError("贴吧未确认发帖成功")
        data = _dict(payload.get("data"))
        thread = _dict(data.get("thread") or payload.get("thread"))
        info = _dict(data.get("info") or payload.get("info"))
        tid = _id(data.get("tid") or payload.get("tid") or thread.get("id") or info.get("tid") or data.get("thread_id") or info.get("thread_id"))
        if not tid:
            raise ProtocolError("贴吧未返回可核验的主题 ID")
        pid = _id(data.get("pid") or payload.get("pid") or thread.get("first_post_id") or info.get("pid") or data.get("post_id") or info.get("post_id"))
        return {"tid": tid, "pid": pid, **({"image_attached": bool(rich)} if image_info else {})}

    async def reply(self, tid, bar, text, parent_pid=None, quote_id=None, *, reply_uid=None,
                    name_show=None, reply_portrait=None, prepared=None, image_info=None, can_fallback=None):
        self._guard_write(bar)
        _id_number(tid)
        for target in (parent_pid, quote_id, reply_uid):
            if target:
                _id_number(target)
        if quote_id and not parent_pid:
            raise ApiError()
        token, fid = prepared if prepared is not None else await self.prepare_write(bar)
        fid = _id(fid)
        self._guard_write(bar, fid=fid)
        pic_tag = self._image_tag(image_info)
        rich = ""
        parse_reply_flag = None
        sub_repostid = parent_pid
        if pic_tag:
            if parent_pid:
                base_text = _web_content(text)["content"]
                prefixed, sub_repostid, parse_reply_flag = self._sub_reply_body(
                    base_text, parent_pid, quote_id, name_show, reply_portrait,
                )
                rich = f"{prefixed}\n{pic_tag}"
            else:
                rich = self._image_content(text, image_info)
        fallback_from_image = False
        if rich:
            try:
                app_fields = dict(
                    kw=bar, fid=fid, tid=tid,
                    tbs=image_info.get("_app_tbs") or token,
                    content=rich, title="", anonymous="0", allow_form_fallback=True,
                )
                if parent_pid:
                    app_fields.update(
                        quote_id=parent_pid,
                        repostid=sub_repostid,
                        floor_num="0",
                    )
                    if parse_reply_flag:
                        app_fields["parse_reply_name_flag"] = parse_reply_flag
                data = await self._form("/c/c/post/add", **app_fields)
            except UnsupportedFormat as error:
                logger.warning("Tieba Dive 配图回复表单被明确拒绝，改发纯文字（%s）", type(error).__name__)
                rich = ""
                fallback_from_image = True
        if not rich:
            if fallback_from_image:
                self._guard_fallback_write(bar, "ENABLE_REPLY", fid=fid)
                if not await self._check_can_fallback(can_fallback):
                    logger.warning("Tieba 回退纯文字被拒（调用方权限复核未通过）")
                    raise ApiError(errmsg="写入权限已撤销")
            else:
                self._guard_write(bar, fid=fid)
                if not await self._check_can_fallback(can_fallback):
                    raise ApiError(errmsg="写入权限已撤销")
            form = dict(ie="utf-8", kw=bar, fid=fid, tid=tid, tbs=token, files="[]",
                        **_web_content(text, rich=bool(parent_pid)))
            if parent_pid:
                form.update(quote_id=parent_pid, repostid=parent_pid, floor_num="0")
                body, repostid, parse_flag = self._sub_reply_body(
                    form["content"], parent_pid, quote_id, name_show, reply_portrait,
                )
                form["content"] = body
                form["repostid"] = repostid
                if parse_flag:
                    form["parse_reply_name_flag"] = parse_flag
            data = await self._json(
                "POST", WEB + "/f/commit/post/add", data=form, web_only_cookie=True,
                headers={"User-Agent": WEB_UA, "Origin": WEB_REFERER_ORIGIN,
                         "Referer": f"{WEB_REFERER_ORIGIN}/p/{tid}"})
        if 0 not in _json_codes(data):
            raise ProtocolError("贴吧未确认回帖成功")
        inner = _dict(data.get("data"))
        new_id = _id(inner.get("pid") or inner.get("post_id") or data.get("pid") or data.get("post_id"))
        image_result = {"image_attached": bool(rich)} if image_info else {}
        if not new_id or new_id == parent_pid:
            return {"pid": parent_pid or "", "spid": "", "accepted": True, **image_result}
        return {"pid": parent_pid or new_id, "spid": new_id if parent_pid else "", **image_result}

    async def find_recent_own_post(self, tid, *, account, text, parent_pid=None,
                                   anonymous=False, sent_at=0):
        if anonymous:
            async with _new_session() as session:
                try:
                    return await self._find_recent_own_post(tid, account, text, parent_pid, sent_at, session)
                except ApiError as error:
                    if type(error) is ApiError and error.code == 4:
                        return ""
                    raise
        return await self._find_recent_own_post(tid, account, text, parent_pid, sent_at, None)

    async def _find_recent_own_post(self, tid, account, text, parent_pid, sent_at, session):
        async def read_page(number):
            if parent_pid:
                parent, posts, meta = await self._floor_page(tid, parent_pid, session=session, page=number)
                if parent["pid"] != parent_pid:
                    raise ProtocolError("贴吧未返回指定父楼")
            else:
                posts, meta, declared_tid = await self._page(tid, session=session, page=number)
                if declared_tid != tid:
                    raise ProtocolError("贴吧未确认目标主题")
            if meta.number(3) not in ({0, 1} if number == 1 else {number}):
                raise ProtocolError("贴吧未返回指定页")
            return posts, meta

        posts, meta = await read_page(1)
        last_page = max(1, meta.number(5))
        if last_page > 1:
            posts, meta = await read_page(last_page)
        core = _reply_text(text)
        missing_timestamp = False
        for post in reversed(posts):
            if not any(account.get(key) and account[key] == post[key] for key in ("uid", "portrait")):
                continue
            body = _reply_text(post["text"])
            if core and core in body:
                if not sent_at or post["created_at"] >= int(sent_at):
                    return post["pid"]
                missing_timestamp |= not post["created_at"]
        empty_floor = parent_pid and not posts and meta.number(3) == 1 and meta.number(5) == 0
        if missing_timestamp or meta.number(6) or (meta.number(5) != last_page and not empty_floor):
            raise ProtocolError("贴吧访客返回的楼层范围不足以核验")
        return ""

    async def public_visible(self, tid, pid, spid=None):
        async with _new_session() as session:
            try:
                if spid:
                    parent, comments, page = await self._floor_page(tid, spid=spid, session=session)
                    complete = _complete_page(page)
                    if parent["pid"] != pid:
                        raise ProtocolError("贴吧未返回指定子楼的父楼")
                    if _find_post(comments, spid):
                        return True
                else:
                    posts, page, declared_tid = await self._page(tid, pid=pid, session=session)
                    complete = declared_tid == tid and _complete_page(page)
                    if declared_tid == tid and (_find_post(posts, pid) if pid else any(post["floor"] == 1 for post in posts)):
                        return True
                    complete = complete and bool(posts)
                if complete:
                    return False
                raise ProtocolError("贴吧访客返回的楼层范围不足以核验")
            except ApiError as error:
                if type(error) is ApiError and error.code == 4:
                    return False
                raise



anonymous_client = TiebaClient('', {})
