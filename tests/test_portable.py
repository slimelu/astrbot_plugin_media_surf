"""Offline contracts for a stock AstrBot install and existing grouped settings."""
from datetime import datetime
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock

import pytest

from astrbot_plugin_media_surf.media import discussion, overseas_http, video_routes
from astrbot_plugin_media_surf.media.bili_surf.integrations import generate
from astrbot_plugin_media_surf.media.core import llm_client
from astrbot_plugin_media_surf.media.core.config import PluginConfig
from astrbot_plugin_media_surf.media.core.share_gate import ShareGate
from astrbot_plugin_media_surf.media.douyin_surf.service import DouyinSurf
from astrbot_plugin_media_surf.media.hot_topics import HotTopics
from astrbot_plugin_media_surf.media.tieba_dive.service import TiebaConfig

PRIVATE = "demo:FriendMessage:owner"


def model(key, *, modalities=("text", "image")):
    return NS(provider_config={"id": key, "type": "openai_chat_completion", "modalities": modalities},
              get_id=lambda: key, get_model=lambda: "compatible",
              text_chat=AsyncMock(return_value=NS(completion_text=key)))


def host(providers, *, caption="", active=None):
    return NS(get_provider_by_id=providers.get,
              get_config=lambda umo=None: {"provider_settings": {"default_image_caption_provider_id": caption}},
              get_using_provider=lambda umo=None: active if umo == PRIVATE else providers.get("default"))


def test_route_precedence_including_missing_and_session_only():
    a, b, c, d = (model(k) for k in ("direct", "caption", "session", "default"))
    context = host({"direct": a, "caption": b, "default": d}, caption="caption", active=c)
    for key, want in [("direct", a), ("gone", b), ("", b)]:
        config = PluginConfig(video_visual_provider_id=key)
        for surf in (True, False):
            assert video_routes.storyboard_provider(context, config, PRIVATE, surf=surf) is want
    context = host({"default": d}, active=c)
    assert video_routes.storyboard_provider(context, umo=PRIVATE) is c
    assert video_routes.storyboard_provider(context) is d
    assert llm_client.vision_providers(context, PluginConfig(), PRIVATE)[0] is c


@pytest.mark.asyncio
async def test_bili_uses_task_then_general_then_host_without_gateway_kwargs(tmp_path, monkeypatch):
    monkeypatch.setattr(llm_client, "record_usage", lambda *a, **kw: None)
    explicit, selected, default = (model(k) for k in ("custom", "watch", "default"))
    context = host({"custom": explicit, "watch": selected, "default": default})
    settings = dict(provider_id="custom", watch_provider_id="watch", service_tier="priority")
    assert await generate(context, settings, "x", purpose="BILI_WATCH") == "watch"
    assert await generate(context, settings, "x", purpose="BILI_REPLY") == "custom"
    assert await generate(context, {}, "x", purpose="BILI_REPLY") == "default"
    for p in (explicit, selected, default):
        assert {"service_tier", "reasoning_effort", "extra_body"}.isdisjoint(p.text_chat.await_args.kwargs)


@pytest.mark.asyncio
async def test_declared_text_only_gets_body_without_frames(monkeypatch):
    monkeypatch.setattr(llm_client, "record_usage", lambda *a, **kw: None)
    plain = model("default", modalities=["text"])
    context = host({"default": plain})
    assert video_routes.storyboard_provider(context) is None
    assert not llm_client.vision_providers(context, PluginConfig())
    assert await generate(context, {}, "文章内容", purpose="BILI_WATCH", images=["frame"]) == "default"
    assert plain.text_chat.await_args.kwargs["image_urls"] == []


@pytest.mark.asyncio
async def test_audio_is_bound_to_the_actual_local_endpoint_not_id_or_model(tmp_path, monkeypatch):
    monkeypatch.setattr(llm_client, "CODEX_PORT", 18080)
    p = model("renamed")
    create = AsyncMock(return_value=NS(choices=[NS(message=NS(content="ok"))]))
    p.client = NS(base_url=f"http://127.0.0.1:{llm_client.CODEX_PORT}/v1", chat=NS(completions=NS(create=create)))
    p.provider_config["custom_extra_body"] = {"service_tier": "priority", "reasoning_effort": "low"}
    assert await llm_client.codex_chat(p, "x", purpose="MEDIA_STORYBOARD", usage_dir=tmp_path, audio="fixture") == "ok"
    request = create.await_args.kwargs
    assert request["model"] == "compatible"
    assert request["messages"][-1]["content"][-1]["type"] == "input_audio"
    assert request["extra_body"] == {"service_tier": "priority", "reasoning_effort": "low"}
    p.client.base_url = "https://remote.example/v1"
    assert not await llm_client.codex_chat(p, "x", purpose="MEDIA_STORYBOARD", audio="fixture")
    assert create.await_count == 1


def test_empty_config_does_not_start_background_actions(tmp_path):
    plugin = NS(_raw_config={}, surf=NS(), _services=NS(data_dir=tmp_path))
    dy = DouyinSurf(plugin)
    assert not dy.enabled and not dy.sharing
    tb = TiebaConfig({})
    assert not tb.get("enabled") and not tb.get("ENABLE_NEW_THREAD") and not tb.get("BARS")
    brief = HotTopics(NS(), NS(), tmp_path, lambda: "")
    assert not brief.enabled and not brief.share_enabled


def test_flat_owner_legacy_false_and_platform_exclusions():
    cfg = PluginConfig.from_mapping({"OWNER_QQ_UMO": PRIVATE, "tieba_dive": {"owner_wechat_umo": "wx:FriendMessage:w"},
        "enable_zhihu_read": False, "discussion": {"disabled_platforms": ["快手", "YouTube", "B站"]}})
    assert cfg.owner_qq_umo == PRIVATE and cfg.owner_wechat_umo == "wx:FriendMessage:w"
    assert all(not discussion._platform_enabled(cfg, key) for key in ("bilibili", "kuaishou", "youtube", "zhihu"))
    assert discussion._platform_enabled(cfg, "wechat")
    assert PluginConfig.from_mapping({"bili_surf": {"owner_umo": PRIVATE}}).owner_qq_umo == PRIVATE


def test_no_invented_proxy(monkeypatch):
    for key in ("HTTPS_PROXY", "HTTP_PROXY", "ALL_PROXY", "https_proxy", "http_proxy", "all_proxy"):
        monkeypatch.delenv(key, raising=False)
    assert overseas_http.proxy() is None
    monkeypatch.setenv("HTTPS_PROXY", "http://proxy.example:8888")
    assert overseas_http.proxy() == "http://proxy.example:8888"


@pytest.mark.asyncio
@pytest.mark.parametrize("owners,mode", [
    (("qq:FriendMessage:10001", ""), "qq_only"),
    (("", PRIVATE), "wechat_only"),
])
async def test_standalone_share_keeps_quiet_hours_and_cooldown(tmp_path, owners, mode):
    target = owners[0] or owners[1]
    now = [datetime(2026, 4, 1, 3).timestamp()]
    context = NS(send_message=AsyncMock(return_value=True))
    gate = ShareGate(context, tmp_path, lambda: owners, {"route_mode": mode}, clock=lambda: now[0])
    try:
        assert not await gate.preview("bili")
        now[0] = datetime(2026, 4, 1, 12).timestamp()
        assert await gate.send("bili", "Example", "https://example.org/", "", "看这里", "once")
        assert [a.args[0] for a in context.send_message.await_args_list] == [target, target]
        assert not await gate.preview("hot")
    finally:
        await gate.close()

@pytest.mark.asyncio
async def test_storyboard_tries_caption_and_session_after_request_failure(tmp_path, monkeypatch):
    monkeypatch.setattr(llm_client, "record_usage", lambda *a, **kw: None)
    frame = tmp_path / "board.jpg"
    frame.write_bytes(b"fixture")
    monkeypatch.setattr(video_routes, "storyboard", AsyncMock(return_value=frame))
    monkeypatch.setattr(video_routes, "image_data_url", lambda raw: "data:image/jpeg;base64,dGVzdA==")
    direct, caption, current = (model(name) for name in ("direct", "caption", "current"))
    direct.text_chat.side_effect = TimeoutError
    caption.text_chat.return_value = NS(completion_text="")
    context = host({"direct": direct, "caption": caption}, caption="caption", active=current)
    pipeline = video_routes.VideoPipeline(context, config=PluginConfig(video_visual_provider_id="direct"))
    result = await pipeline._analyze(frame, tmp_path, umo=PRIVATE, question="颜色", offset=0,
                                     dense=False, allow_audio=False, allow_visual=True, probe=None,
                                     peaks=(), frame_limit=4)
    assert (result["text"], result["provider_id"]) == ("current", "current")
    for item in (direct, caption, current):
        item.text_chat.assert_awaited_once()
        assert item.text_chat.await_args.kwargs["image_urls"] == ["data:image/jpeg;base64,dGVzdA=="]


def test_legacy_automatic_scope_is_not_widened_by_tool_scope():
    from astrbot_plugin_media_surf.media.access.control import is_allowed, is_auto_read_allowed
    cfg = PluginConfig.from_mapping({"access": {"allowed_groups": ["a"], "access_mode": "whitelist",
                                                "group_list": "a,b"}})
    assert not is_allowed("demo:GroupMessage:b", config=cfg)
    assert not is_auto_read_allowed("demo:GroupMessage:b", config=cfg)
    assert is_auto_read_allowed("demo:GroupMessage:a", config=cfg)


def test_legacy_lowercase_owner_is_not_lost_to_inserted_uppercase_default():
    cfg = PluginConfig.from_mapping({"owner_qq_umo": PRIVATE, "OWNER_QQ_UMO": "",
                                     "access": {"owner_qq_umo": "", "OWNER_QQ_UMO": ""}})
    assert cfg.owner_qq_umo == PRIVATE


@pytest.mark.asyncio
@pytest.mark.parametrize("companion", [False, True])
async def test_qq_card_follows_confirmed_text_with_or_without_companion(tmp_path, monkeypatch, companion):
    from astrbot_plugin_media_surf.media.core import host_bridge
    account = "18"
    bot = NS(_wsr_api_clients={account: object()}, call_action=AsyncMock(return_value={"app":"demo", "meta":{ "item":"demo" }}))
    adapter = NS(meta=lambda: NS(id="demo", name="aiocqhttp"), get_client=lambda: bot)
    ctx = NS(get_platform_inst=lambda _: adapter, send_message=AsyncMock(return_value=True))
    api = NS(send_reality_touch_chat=AsyncMock(return_value=True))
    monkeypatch.setattr(host_bridge, "private_api", AsyncMock(return_value=api if companion else None))
    monkeypatch.setattr(host_bridge, "_reality_receipt_scope", AsyncMock(return_value=None))
    delivered = []
    result = await host_bridge.send_share_two_part(ctx, "demo:FriendMessage:31", "精选视频",
             "https://www.bilibili.com/video/BV1xx411c7mD", "once", lambda: delivered.append(1),
             card=("bili", "精选", "作者", "https://example.org/cover.jpg"))
    assert result and delivered == [1]
    assert [c.args[0] for c in bot.call_action.await_args_list] == ["get_mini_app_ark", "send_private_msg"]
    assert bot.call_action.await_args.kwargs["user_id"] == 31
    assert api.send_reality_touch_chat.await_count == int(companion)
    assert ctx.send_message.await_count == int(not companion)


@pytest.mark.asyncio
@pytest.mark.parametrize("visual", [True, False])
async def test_private_douyin_uses_ordinary_speech_provider_and_task_override(tmp_path, monkeypatch, visual):
    from astrbot_plugin_media_surf.media.douyin_surf import service
    task = model("shorts")
    context = host({"shorts": task, "default": model("default")})
    cfg = PluginConfig(enable_video_visual_understanding=visual, discussion_allow_audio_asr=True)
    services = NS(config=cfg, astrbot_context=context, video_cache=NS(), visual=NS(), data_dir=tmp_path)
    plugin = NS(_raw_config={"douyin_surf": {"enabled":True, "provider_id":"shorts"}},
                _terminating=False, surf=NS(), context=context, _services=services)
    services.douyin_surf = service.DouyinSurf(plugin)
    services.douyin_surf.read = AsyncMock(return_value=True)
    monkeypatch.setattr(discussion, "find_ffmpeg", lambda: "ffmpeg")
    monkeypatch.setattr(discussion, "probe_local_video", AsyncMock(return_value=(80, True)))
    seen = []
    async def describe(pipeline, path, **opts):
        seen.append((type(pipeline), pipeline.config.video_visual_provider_id, opts["allow_audio"], opts["allow_visual"]))
        return {"text": "画面" if opts["allow_visual"] else "", "transcript": "说话内容"}
    monkeypatch.setattr(video_routes.VideoPipeline, "describe", describe)
    handler = object.__new__(discussion.VideoDiscussion)
    handler.services = services
    row = {"douyin_private_stream":True, "video_urls":["https://example.org/v"]}
    out = await handler._read_douyin_video(NS(unified_msg_origin=PRIVATE), row)
    assert seen == [(video_routes.VideoPipeline,"shorts",True,visual)]
    assert "说话内容" in out["text"] and bool(out["visual_text"]) == visual


@pytest.mark.asyncio
@pytest.mark.parametrize("level,want", [("visual+audio", "audio_only"), ("visual_only", None)])
async def test_background_text_only_never_records_unseen_frames(tmp_path, monkeypatch, level, want):
    from unittest.mock import Mock
    from astrbot_plugin_media_surf.media.bili_surf.service import BiliSurf
    from astrbot_plugin_media_surf.media.bili_surf.settings import normalize_settings
    monkeypatch.setattr(llm_client, "record_usage", lambda *a, **kw: None)
    slot = model("session", modalities=["text"])
    slot.text_chat.return_value = NS(completion_text='{"objective_fact":"事实","my_reaction":"感想","score":8}')
    surf = object.__new__(BiliSurf)
    surf._closing = False
    surf.context = host({}, active=slot)
    surf.settings = normalize_settings({"enabled":True})
    async def read(ref, **kwargs):
        kwargs["storyboard_path"].write_bytes(b"storyboard")
        return {"evidence_level":level, "title":"示例", "duration":12, "text":"字幕内容" if want else ""}
    reader = AsyncMock(side_effect=read)
    surf.services = NS(config=PluginConfig(owner_qq_umo=PRIVATE), discussion=NS(read_video=reader))
    surf.db = NS(watch_count=lambda *_:0, record_watch=Mock(), add_action=Mock())
    async def safe(call, default):
        return await call
    surf.safe_read = safe
    result = await surf._watch("BV1xx411c7mD", 1)
    assert reader.await_args.kwargs.get("umo") == PRIVATE
    if want:
        assert result["evidence_level"] == want
        assert surf.db.record_watch.call_args.args[0]["evidence_level"] == want
        assert not slot.text_chat.await_args.kwargs["image_urls"]
    else:
        assert result is None
        surf.db.record_watch.assert_not_called()


@pytest.mark.asyncio
async def test_native_and_board_share_total_inference_budget(tmp_path, monkeypatch):
    monkeypatch.setattr(llm_client, "CODEX_PORT", 18080)
    import asyncio
    src = tmp_path / "board.jpg"
    src.write_bytes(b"fixture")
    provider = model("default")
    provider.client = NS(base_url=f"http://127.0.0.1:{llm_client.CODEX_PORT}/v1")
    async def board(*args, tiles, **kwargs):
        tiles.append(src)
        return src
    async def native(*args, **kwargs):
        await asyncio.sleep(0.09)
        return ""
    async def fallback(*args, **kwargs):
        await asyncio.sleep(0.09)
        return "late"
    monkeypatch.setattr(video_routes, "storyboard", board)
    monkeypatch.setattr(video_routes, "native_audio", AsyncMock(return_value="sample"))
    monkeypatch.setattr(video_routes, "frame_urls", lambda tiles: ["frame"])
    monkeypatch.setattr(video_routes, "image_data_url", lambda raw: "frame")
    monkeypatch.setattr(video_routes, "codex_chat", native)
    monkeypatch.setattr(video_routes, "chat_with_fallback", fallback)
    pipeline = video_routes.VideoPipeline(host({"default":provider}), config=NS(storyboard_timeout_sec=0.14))
    pipeline.audio_evidence = AsyncMock(return_value="transcript")
    result = await pipeline._analyze(src, tmp_path, umo=PRIVATE, question="", offset=0, dense=False,
                                     allow_audio=True, allow_visual=True, probe=(300,True), peaks=(), frame_limit=4)
    assert result["text"] == "" and result["transcript"] == "transcript" and result["route"] == "asr"


def test_companion_cards_use_the_same_platform_exclusions(monkeypatch):
    from astrbot_plugin_media_surf.media import companion_bridge
    from astrbot_plugin_media_surf.media.parsing import card_unpacker

    config = PluginConfig.from_mapping({"discussion": {"disabled_platforms": ["B站"]}})
    monkeypatch.setattr(companion_bridge, "_services", NS(config=config))
    urls = ["https://www.bilibili.com/video/BV1abcDEFghi"]
    monkeypatch.setattr(card_unpacker, "collect_components", lambda _: (urls, ["示例卡片"]))
    assert not companion_bridge.share_card_text([])
    urls.append("https://mp.weixin.qq.com/s/demo")
    result = companion_bridge.share_card_text([])
    assert urls[1] in result
    assert urls[0] not in result and "示例卡片" not in result


@pytest.mark.asyncio
async def test_only_strip_video_from_turns_handled_by_media():
    from astrbot_plugin_media_surf.main import MediaSurfPlugin
    event = NS(get_extra=lambda key: False)
    raw = {"type": "video", "label": "示例视频"}
    parts = [raw]
    event._media_surf_video_request = NS(extra_user_content_parts=parts)
    active = NS(context=NS(event=event), messages=[{"content": [raw]}])
    await MediaSurfPlugin.protect_video_evidence_reply(None, event, active)
    assert parts[0] == active.messages[0]["content"][0] == raw
    event.get_extra = lambda key: key == video_routes.VIDEO_TURN
    video_routes.protect_video_reply(event)
    assert parts[0]["type"] == active.messages[0]["content"][0]["type"] == "text"


@pytest.mark.asyncio
async def test_rejected_forum_reply_is_read_without_another_paid_attempt(tmp_path, monkeypatch):
    from unittest.mock import Mock
    from astrbot_plugin_media_surf.media.tieba_dive.jobs import Dive
    from astrbot_plugin_media_surf.media.tieba_dive.store import Store

    provider = model("ordinary")
    provider.text_chat.return_value = NS(completion_text="只有普通文字，没有互动决定。")
    context = host({"default": provider})
    store = Store(tmp_path / "forum", {})
    try:
        dive = Dive(store, NS(), context, {}, host_data=tmp_path, media_data=tmp_path)
        refund = Mock(wraps=store.refund)
        monkeypatch.setattr(store, "refund", refund)
        # Unusable output can never be sent, and must not invite a paid repeat of that page.
        assert not await dive.model("示例", "规则", "GENERATION", floors={})
        assert not dive.last_model_error
        refund.assert_not_called()
        provider.text_chat.return_value = NS(completion_text="")
        assert not await dive.model("示例", "规则", "GENERATION", floors={})
        assert dive.last_model_error
        refund.assert_called_once()
    finally:
        store.close()
