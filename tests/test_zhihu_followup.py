import time
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from astrbot.core.agent.message import ImageURLPart
from astrbot_plugin_media_surf.media import discussion, recent_share, zhihu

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
    assert "原知乎链接未能直接读取" in result and "严禁用不同年份/月份" in result
    assert "浏览器工具" not in result.replace(expected, "")
    assert "run_browser_agent" not in result
    fetch.assert_awaited_once()


def group_event(parts, text="", sender="1"):
    event = event_for(text, sender)
    event.message_obj = SimpleNamespace(message=parts, message_id="fixture")
    event.get_messages = lambda: parts
    event.get_self_id = lambda: "bot"
    event.is_stopped = lambda: False
    extras = {}
    event.get_extra = extras.get
    event.set_extra = extras.__setitem__
    return event


@pytest.mark.parametrize("case", [
    "hit", "question", "expired", "late", "sender", "session", "cid", "gap", "link", "silent", "skip", "command",
    "other_at", "withdrawn", "wake_only",
])
async def test_json_adjacent_followup(handler, monkeypatch, case):
    from astrbot.core.message.components import At, Json, Plain
    from astrbot_plugin_media_surf.media.parsing import card_unpacker

    url = "https://www.zhihu.com/question/123" if case == "question" else "https://zhuanlan.zhihu.com/p/123"
    card = group_event([Json(data={"title": "十二月示例", "url": url + "?share_id=fixture"})])
    card_unpacker.materialize(card, handler.services.config)
    await handler.observe(card)
    handler.services.astrbot_context = SimpleNamespace()
    vote = AsyncMock(return_value={"refer": True})
    monkeypatch.setattr(recent_share, "decide", vote)
    original = handler.recent._items[UMO]
    original.stamp -= {"expired": 1200, "late": 21}.get(case, 8)
    if case == "gap":
        handler.recent.advance(event_for("other"))
    if case == "withdrawn":
        handler.recent.withdraw(card, {"group_id": "1", "message_id": "fixture"})
    text = "作者给出的理由经得起推敲吗"
    if case == "link":
        text = "这篇文章 https://example.org/new"
    if case == "command":
        text = "/help"
    parts = [] if case in {"silent", "wake_only"} else [At(qq="other" if case == "other_at" else "bot")]
    follow = group_event([*parts, Plain(text)], text, "2" if case == "sender" else "1")
    if case == "wake_only":
        follow.is_at_or_wake_command = True
    if case == "session":
        follow.unified_msg_origin += "-other"
    if case == "skip":
        follow.set_extra("_companion_v2_core_reply_context", {"group_participation": {"mode": "skip"}})
    if case not in {"hit", "question"}:
        handler.recent.advance(follow)
        assert await handler.recent.resolve(
            follow, handler.services.astrbot_context, cid="other" if case == "cid" else "conversation",
        ) is None
        vote.assert_not_awaited()
        return
    await handler.observe(follow)
    log = MagicMock()
    monkeypatch.setattr(discussion, "logger", log)
    read = AsyncMock(return_value=dict(answer([]), url=url, has_date=True, http_status=200))
    monkeypatch.setattr(zhihu, "read", read)
    request = SimpleNamespace()
    await handler.inject(follow, request)
    vote.assert_awaited_once()
    read.assert_awaited_once_with(url)
    assert url in request.extra_user_content_parts[0].text
    line = log.info.call_args.args[0] % log.info.call_args.args[1:]
    assert "reason=recent_card status=ok http=200" in line and "has_date=True" in line
    assert url not in line and "示例正文" not in line
    assert UMO not in handler.recent._items


@pytest.mark.parametrize("kind", ["article", "answer", "question"])
async def test_zhihu_dates(handler, monkeypatch, kind):
    urls = {"article": "https://zhuanlan.zhihu.com/p/456", "answer": ANSWER,
            "question": "https://www.zhihu.com/question/123"}
    post = dict(id=456, content="fixture", created_time=1704038400, updated_time="1704124800000")
    async def api(session, path, *args, **kwargs):
        if path == "questions/123":
            return dict(id=123, detail="detail", created=1703952000, updated=0)
        return {"data": [post]} if path.endswith("/answers") else post
    monkeypatch.setattr(zhihu, "_api", api)
    monkeypatch.setattr(zhihu, "_signed", AsyncMock(return_value=post))
    record = await zhihu.fetch(None, urls[kind])
    text = handler.render_records([record], umo=UMO)
    assert "发布：2024-01-01" in text and "更新：2024-01-02" in text
    if kind == "question":
        assert "问题发布：2023-12-31" in text and "回答发布：" in text and "问题更新" not in text
    assert "1970" not in text


async def test_zhihu_partial_question(handler, monkeypatch):
    async def api(session, path, *args, **kwargs):
        if path.endswith("/answers"):
            raise zhihu.aiohttp.ClientResponseError(None, (), status=403)
        return dict(id=123, detail="detail", created="bad", updated_time=0)

    monkeypatch.setattr(zhihu, "_api", api)
    record = await zhihu.fetch(None, "https://www.zhihu.com/question/123")
    assert not record["has_date"] and record["http_status"] == 403
    assert "严禁用不同年份/月份" in handler.render_records([record], umo=UMO)


async def test_zhihu_failure_diagnostic_and_registered_description(handler, monkeypatch):
    import re
    from astrbot.core.provider.register import llm_tools
    from astrbot_plugin_media_surf import main
    from astrbot_plugin_media_surf.media.tools.zhihu_read import read_zhihu

    tool = llm_tools.get_func("zhihu_read")
    assert tool.handler is main.MediaSurfPlugin.zhihu_read
    assert all(word in tool.description for word in ("当前消息", "引用", "群历史", "优先调用 zhihu_read", "月份", "严禁", "截图"))
    log = MagicMock()
    monkeypatch.setattr(discussion, "logger", log)
    error = zhihu.aiohttp.ClientResponseError(None, (), status=403, message="private-detail")
    monkeypatch.setattr(zhihu, "fetch", AsyncMock(side_effect=error))
    monkeypatch.setattr(zhihu, "direct_session", MagicMock())
    result = await read_zhihu(handler.services, event_for(), ANSWER + "?track_code=private-detail")
    assert "private-detail" not in result
    assert "原知乎链接未能直接读取" in result and "截图或关键段落" in result
    args = log.info.call_args.args
    assert re.fullmatch(r"platform=zhihu reason=tool status=unavailable http=403 elapsed_ms=\d+ has_date=False",
                        args[0] % args[1:])


@pytest.mark.parametrize("platform", ["zhihu", "bilibili", "douyin", "xiaohongshu", "wechat"])
@pytest.mark.parametrize("text", ["今天天气怎么样", "今晚吃什么"])
async def test_unrelated_directed_turn_does_not_consume(handler, monkeypatch, platform, text):
    from astrbot.core.message.components import At, Json, Plain

    vote = AsyncMock(return_value={"refer": False})
    monkeypatch.setattr(recent_share, "decide", vote)
    card = group_event([Json(data={})])
    saved = handler.recent.observe(card, (platform, "fixture"), cid="conversation", now=0)
    follow = group_event([At(qq="bot"), Plain(text)], text)
    handler.recent.advance(follow)
    assert handler.recent.take(follow, cid="conversation", now=20, peek=True) is None
    assert await handler.recent.resolve(follow, SimpleNamespace(), cid="conversation", now=20) is None
    vote.assert_awaited_once()
    assert handler.recent._items[UMO] is saved


@pytest.mark.parametrize("sender,age,text", [
    ("1", 21, "这篇文章可信吗"), ("2", 60, "这个视频讲了什么"),
    ("2", 50, "讲啥"), ("1", 45, "第2张"), ("2", 59, "这张图是真的吗"),
    ("1", 60, ""), ("1", 181, "这个视频讲了什么"),
])
async def test_delayed_json_reference_after_interruption(handler, monkeypatch, sender, age, text):
    from astrbot.core.message.components import At, Json, Plain

    target = ("zhihu", ANSWER)
    vote = AsyncMock(return_value={"refer": False})
    monkeypatch.setattr(recent_share, "decide", vote)
    handler.recent.observe(group_event([Json(data={})]), target, cid="conversation", now=0)
    handler.recent.advance(group_event([], "other", "3"))
    follow = group_event([At(qq="bot"), Plain(text)], text, sender)
    handler.recent.advance(follow)
    result = await handler.recent.resolve(follow, SimpleNamespace(), cid="conversation", now=age)
    assert result == (target if age <= 180 else None)
    vote.assert_not_awaited()


@pytest.mark.parametrize("origin", ["fixture:FriendMessage:peer", "fixture:PrivateMessage:peer"])
@pytest.mark.parametrize("vote", [True, False, "true", 1])
async def test_private_json_followup_requires_boolean_true(handler, monkeypatch, origin, vote):
    from astrbot.core.message.components import Json, Plain
    from astrbot_plugin_media_surf.media.parsing import card_unpacker

    decide = AsyncMock(return_value={"refer": vote})
    monkeypatch.setattr(recent_share, "decide", decide)
    card = group_event([Json(data={"title": "测试文章", "url": ANSWER})])
    card.unified_msg_origin = origin
    card_unpacker.materialize(card, handler.services.config)
    await handler.observe(card)
    follow = group_event([Plain("论据充分吗")], "论据充分吗")
    follow.unified_msg_origin = origin
    await handler.observe(follow)
    target = await handler.recent.resolve(follow, SimpleNamespace(), cid="conversation")
    assert target == (("zhihu", ANSWER) if vote is True else None)
    decide.assert_awaited_once()


@pytest.mark.parametrize("auto", [True, False])
def test_question_card_does_not_suggest_browser(handler, auto):
    from astrbot.core.message.components import Json
    from astrbot_plugin_media_surf.media.parsing import card_unpacker

    handler.services.config.auto_read_video_links = auto
    url = "https://www.zhihu.com/question/123"
    card = group_event([Json(data={"title": "示例问题", "url": url})])
    card_unpacker.materialize(card, handler.services.config)
    assert url in card.message_str and "zhihu_read" in card.message_str
    assert "run_browser_agent" not in card.message_str


async def test_private_inject_only_follows_json(handler, monkeypatch):
    from astrbot.core.message.components import Json, Plain
    from astrbot_plugin_media_surf.media.parsing import card_unpacker

    origin = "fixture:FriendMessage:peer"
    handler.services.astrbot_context = SimpleNamespace()
    handler.scope_for_event.return_value = origin + "\nconversation"
    monkeypatch.setattr(recent_share, "decide", AsyncMock(return_value={"refer": True}))
    read = AsyncMock(return_value=answer([]))
    monkeypatch.setattr(zhihu, "read", read)
    link = group_event([Plain(ANSWER)], ANSWER)
    link.unified_msg_origin = origin
    await handler.observe(link)
    assert origin not in handler.recent._items
    card = group_event([Json(data={"title": "示例文章", "url": ANSWER})])
    card.unified_msg_origin = origin
    card_unpacker.materialize(card, handler.services.config)
    await handler.observe(card)
    follow = group_event([Plain("观点成立吗")], "观点成立吗")
    follow.unified_msg_origin = origin
    await handler.observe(follow)
    request = SimpleNamespace()
    await handler.inject(follow, request)
    read.assert_awaited_once_with(ANSWER)
    assert ANSWER in request.extra_user_content_parts[0].text
    assert origin not in handler.recent._items


@pytest.mark.parametrize(("raw", "suffix"), [
    ("mp.weixin.qq.com/s?__biz=abc&mid=1&idx=2&sn=xyz&uin=1", "?__biz=abc&mid=1&idx=2&sn=xyz"),
    ("mp.weixin.qq.com/s/story?mid=1", ""),
    ("b23.tv/abc?p=2&vd_source=x", "?p=2"),
    ("space.bilibili.com/video/BV1234567890?p=3", "?p=3"),
    ("bilibili.com/video/test?p=0", ""),
    ("b23.tv/test?p=2&p=3", ""),
    ("youtu.be/Abc_12-?si=x&t=30", "?t=30"),
    ("youtu.be/Abc_12-?t=1foo", ""),
    ("music.163.com/#/song?id=12345&userid=999&uct2=priv", "#/song?id=12345"),
    ("music.163.com/#/song?id=wrong", None),
    ("music.163.com/#/unknown?id=1", None),
    ("music.163.com/song?id=1&id=2", None),
    ("item.taobao.com/item.htm?id=abc", None),
    ("item.taobao.com/search?id=123", ""),
    ("tieba.baidu.com/f?kz=123&kw=abc", "?kz=123"),
    ("tieba.baidu.com/f?kz=-2", None),
    ("tieba.baidu.com/p/123?kz=2", ""),
    ("weibo.com/detail/123?fid=1034:123", ""),
    ("m.weibo.cn/status/123?fid=1034:123", ""),
    ("video.weibo.com/show?fid=ab%2Fcd", None),
    ("www.xiaohongshu.com/explore/abc?xsec_token=priv&share_id=9", ""),
    ("youtube.com/watch?si=x&v=Abc_12&t=1m30s&pp=y&feature=z", "?v=Abc_12&t=1m30s"),
    ("item.taobao.com/item.htm?id=123&spm=x&ut_sk=y&suid=z", "?id=123"),
    ("weibo.com/show?fid=1034%3A123&luicode=x", "?fid=1034:123"),
    ('mp.weixin.qq.com/s?mid=1', None),
    ('youtube.com/watch?v=bad', None),
    ('youtube.com/watch?t=1', None),
    ('youtube.com/watch?v=Abc_12&v=Abc_13', None),
    ('[fec0::1]/', None),
    ('127.0.0.1/a', None),
    ('192.168.1.1/a', None),
    ('example.org/a%00b', None),
    ('example.org/a%E2%80%AEb', None),
    ('example.org/a\u202eb', None),
])
def test_group_card_display(raw, suffix):
    from astrbot.core.message.components import Json
    from astrbot_plugin_media_surf.media.core.config import PluginConfig
    from astrbot_plugin_media_surf.media.parsing import card_unpacker as cards

    url = "https://" + raw
    from astrbot_plugin_media_surf.media.parsing import share_url
    assert share_url.public_share_url(url) == ("" if suffix is None else url.split("?")[0].split("#")[0] + suffix)
    card = group_event([Json(data={"url": url, "title": "分享"})])
    config = PluginConfig()
    cards.materialize(card, config)
    request = SimpleNamespace(prompt=url)
    cards.inject(card, request, config)
    for text in (card.message_str, request.prompt):
        assert text.count(discussion._READ_LIMIT) == 1
        if suffix is None:
            assert "https://" not in text
            assert cards._AUTO not in text and cards._WEB not in text
        else:
            expected = url.split("?")[0].split("#")[0] + suffix
            assert expected in text.splitlines() or "链接: " + expected in text.splitlines()
            assert "xsec_token" not in text and "userid=" not in text


async def test_signed_xhs_stays_internal(handler):
    from astrbot.core.message.components import Json
    from astrbot_plugin_media_surf.media.parsing import card_unpacker as cards
    from astrbot_plugin_media_surf.media.parsing.message_router import event_sources

    url = "https://www.xiaohongshu.com/explore/" + "a"*24 + "?xsec_token=priv&share_id=9"
    card = group_event([Json(data={"url": url, "title": "笔记"})], url)
    handler.services.config.enable_xiaohongshu_read = True
    cards.materialize(card, handler.services.config)
    assert event_sources(card) == [url]
    await handler.observe(card)
    assert handler.recent._items[UMO].target == ("xiaohongshu", url)
    evidence = handler.render_records([dict(platform="xiaohongshu", url=url, basis="post")], umo=UMO)
    for text in (card.message_str, evidence):
        assert "xsec_token" not in text and "share_id" not in text
        assert "不同帖子" in text and "仅标题相似" in text and "来源和时间" in text


async def test_plain_link_read_limit(handler):
    handler.services.config.discussion_allow_audio_asr = False
    url = "https://example.org/story"
    request = SimpleNamespace(prompt=url, extra_user_content_parts=[])
    await handler.inject(group_event([], url), request)
    assert request.prompt.count(discussion._READ_LIMIT) == 1
    record = dict(platform="wechat", basis="unavailable", verified_blocked=True)
    evidence = handler.render_records([record], umo=UMO)
    assert "截图" in evidence and discussion._READ_LIMIT in evidence


async def test_signed_card_variants_and_reader(handler):
    from astrbot.core.message.components import Json
    from astrbot_plugin_media_surf.media.parsing import card_unpacker as cards
    from astrbot_plugin_media_surf.media.parsing.message_router import event_sources
    from astrbot_plugin_media_surf.media.tools.xhs_read import read_xiaohongshu

    base = "https://www.xiaohongshu.com/explore/" + "a" * 24
    raw = base + "?xsec_token=hidden&share_id=private"
    variants = "[链接](" + raw.replace("&", "&amp;") + "#frag) " + base + "?other=hidden"
    title = "20261221 大模型 Token 价格"
    event = group_event([Json(data={"url": raw, "title": title})], variants)
    services = handler.services
    services.config.enable_xiaohongshu_read = True
    cards.materialize(event, services.config)
    req = SimpleNamespace(prompt=discussion._READ_LIMIT + "\n" + variants)
    cards.inject(event, req, services.config)
    for text in (event.message_str, req.prompt):
        assert title in text and base in text and text.count(discussion._READ_LIMIT) == 1
        assert all(word not in text for word in ("hidden", "private", "xsec_token", "share_id", "#frag"))
        assert "[外部资料结束]\n\n" not in text
    assert event_sources(event) == [raw]
    handler.still_current = AsyncMock(return_value=False)
    services.xhs = SimpleNamespace(read=AsyncMock(return_value={"basis": "post"}))
    await read_xiaohongshu(services, event, base)
    services.xhs.read.assert_awaited_once_with(raw, umo=UMO, event=event)


@pytest.mark.parametrize("platform", ["xiaohongshu", "zhihu", "bilibili"])
@pytest.mark.parametrize("json_card", [True, False])
@pytest.mark.parametrize("case,age,text,hit", [
    ("at", 11, "", True), ("space", 60, " \n\u200b\ufeff ", True),
    ("name", 11, "@小鲸鱼\u200b\n", True), ("late", 60.01, "", False),
    ("gap", 11, "", False), ("reply", 11, "", False),
    ("chat", 11, "今晚吃什么", False), ("joined", 11, "@小鲸鱼今晚吃什么", False),
    ("hidden", 11, "", False), ("other", 11, "", False),
    ("withdraw", 11, "", False), ("replace", 11, "", True),
    ("private", 11, "", False), ("same", 11, "", True),
])
async def test_cross_bare_at(handler, case, platform, json_card, age, text, hit):
    from astrbot.core.message.components import At, Json, Plain, Reply

    recent = handler.recent
    card = group_event([Json(data={})] if json_card else [Plain("link")])
    parts = [At(qq="other" if case == "other" else "bot", name="小鲸鱼")]
    if text or case == "hidden":
        parts.append(Plain(text or "今晚吃什么"))
    if case == "reply":
        parts.insert(0, Reply(id="other"))
    follow = group_event(parts, text, "1" if case == "same" else "2")
    if case == "private":
        card.unified_msg_origin = follow.unified_msg_origin = "fixture:FriendMessage:peer"
    target = (platform, "current")
    if case == "replace":
        recent.observe(group_event([Json(data={})]), (platform, "old"), now=0)
    recent.observe(card, target, now=1)
    if case == "gap":
        recent.advance(group_event([], "插话", "3"))
    if case == "withdraw":
        recent.withdraw(card, {"group_id": "1", "message_id": "fixture"})
    recent.advance(follow)
    expected = target if (hit or (case == "late" and json_card)) else None
    assert recent.take(follow, now=1 + age, peek=True) == expected
    assert await recent.resolve(follow, None, now=1 + age) == expected
    if expected is not None:
        assert recent.take(follow, now=1 + age) is None


@pytest.mark.parametrize("age,hit", [(20, True), (20.01, False)])
def test_same_implicit_deadline(handler, age, hit):
    from astrbot.core.message.components import At, Json, Plain

    recent = handler.recent
    recent.observe(group_event([Json(data={})]), ("zhihu", ANSWER), now=0)
    follow = group_event([At(qq="bot"), Plain("靠谱吗")], "靠谱吗")
    recent.advance(follow)
    assert bool(recent.take(follow, now=age)) is hit
