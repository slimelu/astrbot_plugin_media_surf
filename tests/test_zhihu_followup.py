import time
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from astrbot.core.agent.message import ImageURLPart
from astrbot_plugin_media_surf.media import discussion, zhihu

UMO = "fixture:GroupMessage:1"
SCOPE = UMO + "\nconversation"
MOBILE = "https://m.zhihu.com/question/123/answer/456"
ANSWER = "https://www.zhihu.com/question/123/answer/456"
IMAGE = "https://pic1.zhimg.com/fixture.png"
ATTACHMENT = "data:image/png;base64,fixture"


def event_for(text="", sender="1"):
    return SimpleNamespace(
        unified_msg_origin=UMO, message_str=text, get_sender_id=lambda: sender,
        get_extra=lambda key, default=None: default, get_messages=lambda: [],
    )


@pytest.fixture
def handler(tmp_path, monkeypatch):
    config = SimpleNamespace(group_list=[], processing_timeout=30, auto_read_video_links=True,
                             enable_video_visual_understanding=False)
    services = SimpleNamespace(data_dir=tmp_path, config=config)
    result = discussion.VideoDiscussion.__new__(discussion.VideoDiscussion)
    discussion.DiscussionCache.__init__(result, services)
    result.recent = discussion.RecentShares()
    result.current_cid = AsyncMock(return_value="conversation")
    result.scope_for_event = AsyncMock(return_value=SCOPE)
    services.discussion = result
    monkeypatch.setattr(discussion, "download_images", AsyncMock(return_value=[ATTACHMENT]))
    return result


def answer(images=(IMAGE,)):
    return dict(platform="zhihu", title="原帖", url=ANSWER, basis="post", text="示例正文", images=list(images))


@pytest.mark.asyncio
async def test_unnumbered_followup_attaches_recent_zhihu_image(handler):
    await handler.remember(SCOPE, answer(), sender_id="1")
    await handler.remember(SCOPE, dict(answer(), url=ANSWER + "7"), sender_id="2")
    await handler.remember(
        SCOPE, dict(platform="douyin", title="视频", url="video", basis="post", text="文案",
                    images=["https://p.douyinpic.com/cover.png"], douyin_video=True),
        sender_id="1",
    )
    request = SimpleNamespace()
    await handler.inject(event_for("这个图是否属实"), request)
    content, image = request.extra_user_content_parts
    assert f"来源：{ANSWER}\n" in content.text
    assert isinstance(image, ImageURLPart) and image.image_url.url == ATTACHMENT
    discussion.download_images.assert_awaited_once_with([IMAGE], zhihu.REFERER, zhihu.IMAGE_DOMAINS, ordered=True)
    assert all(not row.get("focus_interrupted") for row in handler._sessions[SCOPE])


@pytest.mark.asyncio
async def test_unnumbered_followup_limits_gallery_and_reports_missing_slots(handler):
    gallery = [f"https://pic1.zhimg.com/{i}.png" for i in range(7)]
    await handler.remember(SCOPE, answer(gallery), sender_id="1")
    discussion.download_images.return_value = [ATTACHMENT, None, ATTACHMENT, ATTACHMENT, ATTACHMENT, ATTACHMENT]
    request = SimpleNamespace()
    await handler.inject(event_for("图里画的是什么"), request)
    content, *images = request.extra_user_content_parts
    assert len(images) == 5
    assert "配图共 7 张，本轮仅载入前 6 张" in content.text
    assert "已附原图第 1、3、4、5、6 张" in content.text
    assert "原图第 2 张暂未取得" in content.text
    discussion.download_images.assert_awaited_once_with(
        gallery[:6], zhihu.REFERER, zhihu.IMAGE_DOMAINS, ordered=True,
    )


@pytest.mark.asyncio
async def test_unnumbered_followup_resolves_explicit_title_before_recency(handler):
    await handler.remember(SCOPE, dict(answer(), title="火星风暴"), sender_id="1")
    await handler.remember(SCOPE, dict(answer(), title="海岛天气", url=ANSWER + "7"), sender_id="1")
    request = SimpleNamespace()
    await handler.inject(event_for("《火星风暴》里的这张图"), request)
    content, image = request.extra_user_content_parts
    assert f"来源：{ANSWER}\n" in content.text
    assert isinstance(image, ImageURLPart)


@pytest.mark.asyncio
@pytest.mark.parametrize("query", [
    "他有什么企图", "看地图", "这个地图怎么走", "我想修图", "蓝图中有标注",
    "我今天负责给文章配图", "给我个公众号配图建议", "如何批量保存原图？", "我要修图，改完存到原图目录",
])
async def test_unrelated_words_do_not_attach_images(handler, query):
    await handler.remember(SCOPE, answer(), sender_id="1")
    request = SimpleNamespace()
    await handler.inject(event_for(query), request)
    assert not any(isinstance(part, ImageURLPart) for part in getattr(request, "extra_user_content_parts", []))
    discussion.download_images.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("focus", [{"focus_interrupted": True}, {"last_selected_at": time.time() - 1900}])
async def test_unnumbered_followup_cannot_restore_expired_focus(handler, focus):
    await handler.remember(SCOPE, answer(), sender_id="1")
    handler._sessions[SCOPE][-1].update(focus)
    request = SimpleNamespace()
    await handler.inject(event_for("这张海报是真的吗"), request)
    assert not hasattr(request, "extra_user_content_parts")
    discussion.download_images.assert_not_awaited()


@pytest.mark.asyncio
async def test_numbered_out_of_range_keeps_existing_prompt(handler):
    await handler.remember(SCOPE, answer(), sender_id="1")
    request = SimpleNamespace()
    await handler.inject(event_for("这张图的第 9 张"), request)
    (content,) = request.extra_user_content_parts
    assert "该内容共有 1 张配图，请确认图号。" in content.text
    discussion.download_images.assert_not_awaited()


def test_mobile_answer_and_question_identification():
    assert zhihu.target(MOBILE) == ANSWER
    assert zhihu.target("https://m.zhihu.com/question/123") == "https://www.zhihu.com/question/123"
    assert zhihu.is_question_link("https://m.zhihu.com/question/123")
    assert not zhihu.is_question_link(MOBILE)


@pytest.mark.asyncio
async def test_registered_tool_reads_and_remembers_in_current_scope(handler, monkeypatch):
    from astrbot.core.provider.register import llm_tools
    from astrbot_plugin_media_surf.main import MediaSurfPlugin

    tool = llm_tools.get_func("zhihu_read")
    assert tool is not None and tool.handler is MediaSurfPlugin.zhihu_read
    async def run_foreground(call, *args, **kwargs):
        return await call(*args, **kwargs)

    plugin = SimpleNamespace(_services=handler.services, run_foreground=run_foreground)
    read = AsyncMock(return_value=answer())
    monkeypatch.setattr(zhihu, "read", read)
    result = await tool.handler(plugin, event_for(), MOBILE)
    read.assert_awaited_once_with(ANSWER)
    assert "示例正文" in result and "配图：1 张" in result and ANSWER in result
    assert handler._sessions[SCOPE][-1]["sender_id"] == "1"


@pytest.mark.asyncio
@pytest.mark.parametrize("path", ["/question/123", "/answer/456"])
async def test_tool_preserves_zhihu_read_limit(handler, monkeypatch, path):
    from astrbot_plugin_media_surf.media.tools.zhihu_read import read_zhihu

    fetch = AsyncMock(side_effect=ValueError("fixture"))
    monkeypatch.setattr(zhihu, "fetch", fetch)
    monkeypatch.setattr(zhihu, "direct_session", MagicMock())
    url = "https://www.zhihu.com" + path
    await handler.remember(SCOPE, dict(answer(), url=url), sender_id="1")
    result = await read_zhihu(handler.services, event_for(), "https://m.zhihu.com" + path)
    fetch.assert_awaited_once()
    assert ("问题聚合页未开放匿名直读" if path.startswith("/question") else "暂时无法读取知乎公开内容") in result
    assert handler._sessions[SCOPE][-1]["images"] == [IMAGE]


@pytest.mark.asyncio
async def test_tool_rejects_disallowed_origin_and_foreign_url_without_read(handler, monkeypatch):
    from astrbot_plugin_media_surf.media.tools.zhihu_read import read_zhihu

    read = AsyncMock(side_effect=AssertionError("unexpected read"))
    monkeypatch.setattr(zhihu, "read", read)
    assert await read_zhihu(handler.services, event_for(), "https://example.org/answer/456") == ""
    handler.services.config.group_list = ["2"]
    handler.services.config.access_mode = "whitelist"
    assert await read_zhihu(handler.services, event_for(), MOBILE) == ""
    read.assert_not_awaited()


@pytest.mark.asyncio
async def test_tool_discards_result_after_conversation_switch(handler, monkeypatch):
    from astrbot_plugin_media_surf.media.tools.zhihu_read import read_zhihu

    handler.scope_for_event.side_effect = [SCOPE, UMO + "\nother"]
    monkeypatch.setattr(zhihu, "read", AsyncMock(return_value=answer()))
    assert await read_zhihu(handler.services, event_for(), MOBILE) == ""
    assert not handler._sessions


@pytest.mark.asyncio
async def test_tool_checks_scope_again_after_cache_write(handler, monkeypatch):
    from astrbot_plugin_media_surf.media.tools.zhihu_read import read_zhihu

    handler.scope_for_event.side_effect = [SCOPE, SCOPE, UMO + "\nother"]
    monkeypatch.setattr(zhihu, "read", AsyncMock(return_value=answer()))
    assert await read_zhihu(handler.services, event_for(), MOBILE) == ""
    assert list(handler._sessions) == [SCOPE]


@pytest.mark.asyncio
@pytest.mark.parametrize("entrypoint", ["auto", "tool"])
async def test_unreadable_zhihu_question_routes_to_search(handler, monkeypatch, entrypoint):
    from astrbot_plugin_media_surf.media.tools.zhihu_read import read_zhihu

    url = "https://www.zhihu.com/question/123"
    fetch = AsyncMock(side_effect=ValueError("fixture"))
    monkeypatch.setattr(zhihu, "fetch", fetch)
    monkeypatch.setattr(zhihu, "direct_session", MagicMock())

    if entrypoint == "auto":
        request = SimpleNamespace()
        await handler.inject(event_for(url + "?utm_psn=fixture"), request)
        [part] = request.extra_user_content_parts
        result = part.text
    else:
        result = await read_zhihu(handler.services, event_for(), url)

    expected = (
        "知乎问题聚合页未开放匿名直读，暂未取得回答正文"
        "（未登录浏览器同样会被 40362 拦截，请勿调用浏览器工具打开该链接；"
        "请直接用内置联网搜索检索该知乎问题链接或题号，"
        "若搜索未收录再自然请对方点进具体回答发带 /answer/ 的链接或截图）。"
    )
    assert expected in result
    assert "浏览器工具" not in result.replace(expected, "")
    assert "run_browser_agent" not in result
    fetch.assert_awaited_once()
