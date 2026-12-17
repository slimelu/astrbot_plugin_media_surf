"""Read-only requests. API shapes from yunsur/douyin-mcp ad31354e6723.
Native signing sources from Evil0ctal/Douyin_TikTok_Download_API f8333fe68d08.
"""
import asyncio
from contextlib import asynccontextmanager
from contextvars import ContextVar
from email.utils import parsedate_to_datetime
import json
import logging
import re
import time
from urllib.parse import quote, urlencode, urlsplit, parse_qs

import httpx

from .signing.abogus import ABogus
from .signing import websign

BASE = "https://www.douyin.com"
LIMIT = 30 * 1024 * 1024
RISK = re.compile(r"captcha|bdturing|verify|verification|login|passport|challenge|__ac_nonce|验证|滑块|登录|操作频繁|访问频繁|风控", re.I)


class Stop(Exception):
    """Only static diagnostic labels may be passed to this exception."""


def check_headers(r):
    for cookie in r.headers.get_list("set-cookie"):
        if re.match(r"(?i)^\s*(?:sessionid(?:_ss)?|sid_tt)=", cookie):
            if (not cookie.partition("=")[2].split(";")[0].strip(' "')
                    or re.search(r"(?i);\s*max-age\s*=\s*(?:0|-\d+)\b", cookie)):
                raise Stop("logout")
            if expires := re.search(r"(?i);\s*expires=([^;]+)", cookie):
                try:
                    if parsedate_to_datetime(expires[1]).timestamp() <= time.time():
                        raise Stop("expired")
                except (ValueError, TypeError, OverflowError, OSError):
                    raise Stop("unknown-session")
    if r.headers.get("x-vc-bdturing-parameters"):
        raise Stop("bdturing")
    if r.headers.get("x-tt-verify-passport-decision"):
        raise Stop("passport")
    if RISK.search(r.headers.get("location", "")) or r.status_code in (401, 403, 429):
        raise Stop("restricted")
    if "html" in r.headers.get("content-type", "").lower():
        raise Stop("html")


def check_json(d):
    _check_status(d, envelope=True)


def _check_status(d, *, envelope=False):
    if isinstance(d, list):
        for sub in d:
            _check_status(sub)
    if not isinstance(d, dict):
        return
    failed = d.get("status_code", d.get("error_code", 0)) not in (0, "0", None)
    for k, v in d.items():
        if k in ("is_login", "is_logged_in", "login_status") and v in (False, "0", "false", "logout"):
            raise Stop("logout")
        if k in ("login_required", "need_login", "need_verify", "need_captcha",
                 "verify_required", "verify_url", "verify_center_decision_conf",
                 "captcha", "verify_info", "verify_data") and v and v not in ("0", "false"):
            raise Stop("verification")
        # Generic description/message fields also occur in successful video and author records.
        diagnostic = k in ("status_msg", "error", "error_msg", "redirect_url", "status_message", "err_msg")
        if (envelope or failed) and "aweme_id" not in d and k in ("message", "type", "reason"):
            diagnostic = True
        if failed and k == "description" and "aweme_id" not in d:
            diagnostic = True
        if diagnostic and isinstance(v, str) and RISK.search(v):
            raise Stop("challenge-or-login")
        if isinstance(v, (list, dict)):
            _check_status(v, envelope=k in ("error", "status"))


def request_parts(kind, cookies, ua, keyword="猫咪"):
    ver = re.search(r"Chrome/([\d.]+)", ua).group(1)
    headers = {"User-Agent": ua, "Referer": BASE + "/", "Accept-Language": "zh-CN,zh;q=0.9",
               "Accept": "application/json, text/plain, */*", "Sec-Fetch-Dest": "empty",
               "Sec-Fetch-Mode": "cors", "Sec-Fetch-Site": "same-origin"}
    q = dict(device_platform="webapp", aid="6383", channel="channel_pc_web")
    body = ""
    search = kind == "search"
    if kind == "hot":
        path = "/aweme/v1/web/hot/search/list/"
        q.update(detail_list=1, source=6, main_billboard_count=5)
        headers["Referer"] += "search/"
    elif search:
        path = "/aweme/v1/web/general/search/single/"
        q.update(search_channel="aweme_general", enable_history=0, keyword=keyword,
                 search_source="normal_search", query_correct_type=1, is_filter_search=0,
                 from_group_id="", disable_rs=0, offset=0, count=15, need_filter_settings=1,
                 list_type="single", pc_search_top_1_params='{"enable_ai_search_top_1":1}', search_id="")
        headers["Referer"] += "search/" + quote(keyword) + "?type=general"
    elif kind == "detail" and re.fullmatch(r"[0-9]{5,24}", keyword):
        path = "/aweme/v1/web/aweme/detail/"
        headers["Referer"] += "video/" + keyword
        q.update(aweme_id=keyword, request_source=600, origin_type="video_page")
    elif kind != "feed":
        raise ValueError("unsupported endpoint")
    q.update(update_version_code=170400, pc_client_type=1, pc_libra_divert="Windows",
             support_h265=1, support_dash=0, cpu_core_num=8,
             version_code=190600 if search else 170400, version_name="19.6.0" if search else "17.4.0",
             cookie_enabled="true", screen_width=1920, screen_height=1080,
             browser_language="zh-CN", browser_platform="Win32", browser_name="Chrome",
             browser_version=ver, browser_online="true", engine_name="Blink", engine_version=ver,
             os_name="Windows", os_version=10, device_memory=8, platform="PC",
             downlink=10, effective_type="4g", round_trip_time=50)
    if kind == "detail":
        q.update(version_code=190500, version_name="19.5.0")
    if kind == "feed":
        path = "/aweme/v2/web/module/feed/"
        q.update(module_id=3003101, count=10, filterGids="", presented_ids="", refresh_index=1,
                 refer_id="", refer_type=10, pull_type=0,
                 awemePcRecRawData='{"is_xigua_user":0,"danmaku_switch_status":0,"is_client":false}',
                 use_lite_type=1, pre_log_id="", pre_item_ids="", pre_room_ids="", pre_item_from="sati", xigua_user=0)
        body = "encoded_pre_item_ids=&encoded_pre_room_ids="
        headers.update({"Content-Type": "application/x-www-form-urlencoded; charset=UTF-8", "Origin": BASE})
    for key in ("webid", "web_id", "tt_webid", "tt_webid_v2"):
        if cookies.get(key, "").isdigit():
            q["webid"] = cookies[key]
            break
    if cookies.get("UIFID"):
        q["uifid"] = headers["uifid"] = cookies["UIFID"]
    fp = cookies.get("s_v_web_id")
    extra = dict(verifyFp=fp, fp=fp) if fp else {}
    if not search:
        q.update(extra)
    q["msToken"] = cookies.get("msToken", "")
    q["a_bogus"] = ABogus(ua).get_value(urlencode(q, quote_via=quote), body=body)
    if search:
        q.update(extra)
    query = urlencode(q, quote_via=quote)
    if kind == "detail" and (uifid := websign.pick_uifid(cookies)):
        query, _, signed = websign.sign([(k, str(v)) for k, v in q.items()], uifid)
        headers.update(signed)
    return BASE + path + "?" + query, headers, body


@asynccontextmanager
async def direct():
    # httpx INFO includes signed query strings, httpcore DEBUG can include Set-Cookie.
    private = ContextVar("douyin_private", default=False)
    def public_only(record):
        return not private.get()
    logs = [logging.getLogger(k) for k in ("httpx", "httpcore.http11", "httpcore.connection", "httpcore.http2")]
    token = private.set(True)
    for log in logs:
        log.addFilter(public_only)
    try:
        async with httpx.AsyncClient(trust_env=False, follow_redirects=False, timeout=9) as client:
            yield client
    finally:
        for log in logs:
            log.removeFilter(public_only)
        private.reset(token)


def clean_cdn(url):
    if not isinstance(url, str) or not url.startswith("https://") or re.search(r"[\x00-\x20\\]", url):
        return False
    p = urlsplit(url)
    if not re.fullmatch(r"[a-zA-Z0-9.-]+\.(douyinvod|douyinpic|bytecdn|byteimg|zjcdn|ixigua|bytevcloud)\.com", p.netloc):
        return False
    query = parse_qs(p.query)
    return "playwm" not in p.path.lower() and all(v == "0" for k in ("watermark", "wm", "is_watermark") for v in query.get(k, []))


def candidate(item):
    stats = item.get("statistics")
    stats = stats if isinstance(stats, dict) else {}
    author = item.get("author")
    author = author if isinstance(author, dict) else {}
    anchor = item.get("anchor_info")
    commerce = any(item.get(k) not in (None, False, "", "0", "false", [], {})
                   for k in ("is_ads", "is_commerce", "is_ecom", "commerce_info", "product_id", "promotions"))
    if isinstance(anchor, dict):
        commerce |= str(anchor.get("type")) in {"3", "33", "35"} or bool(
            re.search("购物车|商品|小黄车|下单|同款|店铺|购买|product_id|promotion_id|shop_id", str(anchor)))
    result = {"id": str(item["aweme_id"]), "title": str(item.get("desc") or "")[:120],
              "author_uid": str(author.get("uid") or item.get("author_uid") or ""), "commerce": commerce}
    for name in ("digg_count", "comment_count", "collect_count", "share_count"):
        value = stats.get(name)
        result[name] = int(value) if str(value).isascii() and str(value).isdecimal() and len(str(value)) <= 18 else None
    return result


def clips(d):
    if isinstance(d, list):
        for item in d:
            yield from clips(item)
    if not isinstance(d, dict):
        return
    video = d.get("video")
    if isinstance(video, dict) and re.fullmatch(r"[0-9]{5,24}", str(d.get("aweme_id", ""))):
        ms = video.get("duration") or d.get("duration") or 0
        if d.get("images") or d.get("is_ads") or not isinstance(ms, (int, float)) or not 0 < ms <= 300000:
            return
        for addr in [video.get("play_addr")] + [b.get("play_addr") for b in video.get("bit_rate") or [] if isinstance(b, dict)]:
            if not isinstance(addr, dict):
                continue
            size = int(addr.get("data_size") or 0)
            if size > LIMIT:
                continue
            for url in addr.get("url_list") or []:
                if clean_cdn(url):
                    yield d, url, size or ms * 200
                    break
        return
    for sub in d.values():
        yield from clips(sub)


def hot_error(exc, status):
    if status and status != 200:
        return f"http_{status}"
    if isinstance(exc, (TimeoutError, httpx.TimeoutException)):
        return "timeout"
    if isinstance(exc, Stop):
        return "parse_error" if str(exc) in {"empty", "non-json", "unexpected-envelope"} else "restricted"
    if isinstance(exc, httpx.ConnectError):
        return "connect_error"
    if isinstance(exc, (httpx.HTTPError, OSError)):
        return "network_error"
    return "unavailable"


async def fetch(kind, jar, ua, keyword="猫咪", *, request_state=None):
    url, headers, body = request_parts(kind, jar, ua, keyword)
    async with asyncio.timeout(10), direct() as c:
        c.cookies.update(jar)
        async with c.stream("POST" if body else "GET", url, headers=headers, content=body or None) as r:
            if request_state is not None:
                request_state.status = r.status_code
            check_headers(r)
            raw = bytearray()
            async for block in r.aiter_bytes():
                raw.extend(block)
                if len(raw) > 12 * 1024 * 1024:
                    raise Stop("oversize")
            if not raw.strip():
                raise Stop("empty")
            try:
                d = json.loads(raw)
            except ValueError:
                raise Stop("non-json")
            check_json(d)
            if not isinstance(d, dict):
                raise Stop("unexpected-envelope")
            code = d.get("status_code")
            if r.status_code != 200 or code not in (0, "0"):
                raise Stop("rejected")
            return d


async def download(url, ua, path):
    if not clean_cdn(url):
        raise ValueError("invalid CDN")
    async with asyncio.timeout(10), direct() as c:
        async with c.stream("GET", url, headers={"User-Agent": ua, "Referer": BASE + "/",
                            "Accept-Encoding": "identity"}) as r:
            check_headers(r)
            if r.status_code != 200 or int(r.headers.get("content-length") or 0) > LIMIT:
                raise ValueError("media-rejected-or-large")
            with path.open("xb") as f:
                async for block in r.aiter_bytes(65536):
                    if not f.tell() and block[4:8] != b"ftyp":
                        raise Stop("non-mp4")
                    if f.tell() + len(block) > LIMIT:
                        raise ValueError("media-budget")
                    f.write(block)
                if f.tell() < 16:
                    raise Stop("short-media")
