
from types import SimpleNamespace

import pytest

from astrbot_plugin_media_surf.media import wechat

HOME = "https://mp.weixin.qq.com"
START = HOME + "/s/short"
ARTICLE = HOME + "/s?__biz=example&mid=123&idx=1&sn=example&chksm=" + "ab" * 8
IMAGE = "https://mmbiz.qpic.cn/mmbiz_png/fixture/0"
PAGE = f'<div id="js_content">正文<img data-src="{IMAGE}"></div>'.encode()


@pytest.fixture(autouse=True)
def no_network_fallback(monkeypatch):
    def unexpected_request(*args, **kwargs):
        pytest.fail("tests must inject a mock session")

    monkeypatch.setattr(wechat, "direct_session", unexpected_request)


class Session:
    def __init__(self, responses, **options):
        self.responses = iter(responses)
        self.options = options
        self.urls = []
        self.closed = False

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        self.closed = True

    async def get(self, url, *, allow_redirects, content_callback):
        assert not allow_redirects
        self.urls.append(url)
        status, location, body = next(self.responses)
        if body:
            assert content_callback(body) == len(body)
        return SimpleNamespace(status_code=status, headers={"Location": location})


def test_curl_same_host_and_ordered_image(monkeypatch):
    import asyncio
    from curl_cffi import requests

    def make_session(**options):
        session.options = options
        return session

    session = Session([(302, "/s/second", b""), (307, ARTICLE, b""), (200, "", PAGE)])
    monkeypatch.setattr(requests, "AsyncSession", make_session)
    result = asyncio.run(wechat.read(START))
    assert session.urls == [START, HOME + "/s/second", ARTICLE]
    assert session.closed
    assert session.options["impersonate"] == "chrome"
    assert session.options["trust_env"] is False
    assert session.options["proxies"] == {"http": "", "https": ""}
    assert session.options["headers"]["Referer"] == HOME + "/"
    assert result["text"] == "正文" and result["images"] == [IMAGE]


@pytest.mark.parametrize("location, blocked", [
    ("/mp/wappoc_appmsgcaptcha?action=show", True),
    ("/mp/appmsg%63aptcha", True),
    ("https://example.org/s/short", False),
    ("https://mp.weixin.qq.com@127.0.0.1/s/short", False),
    ("https://mp.weixin.qq.com:80/s/short", False),
    ("http://mp.weixin.qq.com/s/short", False),
    ("/other", False),
])
def test_redirect_stops_before_request(monkeypatch, location, blocked):
    import asyncio
    from curl_cffi import requests

    session = Session([(302, location, b"")])
    monkeypatch.setattr(requests, "AsyncSession", lambda **options: session)
    result = asyncio.run(wechat.read(START))
    assert session.urls == [START]
    assert session.closed
    assert result["basis"] == "unavailable"
    assert result.get("verified_blocked", False) is blocked
    if blocked:
        assert result["url"] == START
        assert result["text"] == "触发微信安全验证，未取得公众号正文与配图"



def test_redirect_budget_and_body_limit(monkeypatch):
    import asyncio
    from curl_cffi import requests
    from curl_cffi.curl import CURL_WRITEFUNC_ERROR
    from curl_cffi.requests.exceptions import RequestException

    session = Session([(302, "/s/next", b"")] * 3)
    monkeypatch.setattr(requests, "AsyncSession", lambda **options: session)
    assert asyncio.run(wechat.read(START))["basis"] == "unavailable"
    assert session.urls == [START, HOME + "/s/next", HOME + "/s/next"]
    assert session.closed

    class Oversized(Session):
        async def get(self, url, *, allow_redirects, content_callback):
            chunk = b"x" * (6 * 1024 * 1024)
            assert content_callback(chunk) == len(chunk)
            assert content_callback(b"x") == CURL_WRITEFUNC_ERROR
            raise RequestException("fixture")

    session = Oversized([])
    assert asyncio.run(wechat.read(START))["basis"] == "unavailable"
    assert session.closed


def test_fallback_stops_verification_and_releases_response(monkeypatch):
    import asyncio
    from contextlib import asynccontextmanager

    class Fallback(Session):
        @asynccontextmanager
        async def get(self, url, *, allow_redirects):
            assert url == START and not allow_redirects
            yield SimpleNamespace(status=302, headers={"Location": "/mp/appmsgcaptcha"})
            self.released = True

    session = Fallback([])
    monkeypatch.setattr(wechat, "curl_requests", None)
    monkeypatch.setattr(wechat, "direct_session", lambda headers: session)
    assert asyncio.run(wechat.read(START))["verified_blocked"]
    assert session.closed and session.released


def test_tool_render_and_ordered_attachments(monkeypatch):
    import asyncio
    from unittest.mock import AsyncMock

    from astrbot_plugin_media_surf.media import discussion
    from astrbot_plugin_media_surf.media.tools import wechat_read

    record = wechat.parse_html(PAGE.decode(), START)
    scope = "fixture"
    event = SimpleNamespace(unified_msg_origin="fixture:GroupMessage:1")
    handler = discussion.VideoDiscussion.__new__(discussion.VideoDiscussion)
    handler._closed = False
    handler.turn_order = lambda event: 1
    handler.sender_id = lambda event: "1"
    handler.scope_for_event = AsyncMock(return_value=scope)
    handler.prepare_text = AsyncMock()
    handler.remember = AsyncMock()
    services = SimpleNamespace(config=SimpleNamespace(enable_video_visual_understanding=False), discussion=handler)
    handler.services = services
    monkeypatch.setattr(wechat_read, "is_allowed", lambda *args, **kwargs: True)
    read = AsyncMock(return_value=record)
    monkeypatch.setattr(wechat, "read", read)
    result = asyncio.run(wechat_read.read_wechat_article(services, event, ARTICLE))
    read.assert_awaited_once_with(ARTICLE)
    assert "配图：1 张" in result and "正文" in result
    handler.remember.assert_awaited_once_with(scope, record, sender_id="1", turn_order=1)

    from astrbot.core.agent.message import ImageURLPart

    handler.recent = SimpleNamespace(consumed=lambda *args, **kwargs: None)
    services.config.processing_timeout = 30
    services.config.auto_read_video_links = True
    handler.current_cid = AsyncMock(return_value="")
    monkeypatch.setattr(discussion, "is_auto_read_allowed", lambda *args, **kwargs: True)
    monkeypatch.setattr(discussion, "event_sources", lambda event, **kwargs: [START])
    monkeypatch.setattr(discussion, "_web_card_urls", lambda event: set())
    monkeypatch.setattr(discussion, "event_targets", lambda event, **kwargs: [])
    image_data = "data:image/png;base64,fixture"
    download = AsyncMock(return_value=[image_data])
    monkeypatch.setattr(discussion, "download_images", download)
    request = SimpleNamespace()
    asyncio.run(handler.inject(event, request))
    download.assert_awaited_once_with([IMAGE], START, ("qpic.cn",), ordered=True)
    assert any(isinstance(part, ImageURLPart) and part.image_url.url == image_data
               for part in request.extra_user_content_parts)

    blocked = wechat.parse_html("<div>环境异常，需完成验证后才能访问</div>", START)
    read.return_value = blocked
    result = asyncio.run(wechat_read.read_wechat_article(services, event, START))
    assert blocked["verified_blocked"]
    assert "请对方直接截图发来查看；严禁脑补未读到的正文细节。" in result



def test_article_text_can_discuss_verification():
    page = '<div id="js_content">环境异常后需验证采样数据</div>'
    result = wechat.parse_html(page, START)
    assert result["basis"] == "post"
