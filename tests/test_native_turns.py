"""Offline owner consent, transport selection, evidence handoff and cleanup."""
from pathlib import Path
import sys
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, MagicMock, Mock
from threading import Event
import asyncio
import shutil

import pytest
from astrbot.core.agent.tool import FunctionTool, ToolSet
from astrbot.core.message.components import At, File, Plain, Reply, Video
from astrbot_plugin_media_surf.main import MediaSurfPlugin
from astrbot_plugin_media_surf.media import companion_bridge as bridge, native_video as native, video_routes as routes
from astrbot_plugin_media_surf.media.core.config import PluginConfig
from astrbot_plugin_media_surf.media.parsing.card_unpacker import event_videos


CFG = PluginConfig(owner_wechat_umo="wechat:FriendMessage:owner", owner_qq_umo="demo:FriendMessage:owner",
                   enable_native_video_api=True, native_video_model="test-vision-model")


def event(text, *parts, mid="1", platform="wechat", sender="owner", room="room", key=""):
    raw = dict(self_id="bot", group_id=room, user_id=sender, message_id=mid, message=[])
    if key:
        raw[key] = {"duration": 4}
    origin = f"{platform}:GroupMessage:{room}" if room else f"{platform}:FriendMessage:{sender}"
    obj = NS(message_id=mid, raw_message=raw, message=[Plain(text), *parts])
    extra = {}
    ev = NS(message_obj=obj, message_str=text, get_messages=lambda: obj.message, get_self_id=lambda: "bot",
            get_platform_id=lambda: platform, unified_msg_origin=origin, get_group_id=lambda: room,
            is_private_chat=lambda: not room, get_sender_id=lambda: sender, _media_surf_turn_cid="turn",
            get_extra=extra.get, set_extra=extra.__setitem__)
    native.capture(ev, CFG)
    return ev


@pytest.mark.parametrize("text", [
    "精看下这个视频，35秒那里说了啥喵", "用视频API帮我精看下刚才发的那个", "精看下这里是不是穿帮了呢？",
    "这个也帮我精看一下吧", "顺便精看上面那个", "  @助手 精看这个喵", "请帮我逐秒看，声音对不对？",
    "精看下这个，后面那个标志是什么意思？", "精看第一个", "刚才那个也精看下", "精看呀", "精看哦",
    "精看啊", "精看嘛", "精看哈", "精看呢", "精看一下，里面那个人是不是没看清？",
])
def test_commands(text):
    ev = event(text, At(qq="bot"))
    assert native.requested(ev, CFG) and not ev._native_attachment


@pytest.mark.parametrize("text", [
    "精看是什么", "怎么用精看", "精看怎么收费", "精看视频多少钱？", "精看功能怎么用", "精看吗？",
    "精看是不是收费的", "精看收不收费", "精看一下需要收费吗", "精看视频会不会扣费", "精看有啥用", "精看下，先别传视频",
    "别精看", "不要用精看", "不用视频API", "别花钱看", "精看下，先别上传", "精看，还是不要用视频API",
    "精看，别花钱看", "精看一下，取消吧", "如果我说精看", "看看就好", "刚才精看过了", "精看要钱吗",
])
def test_no_consent(text):
    assert not native.requested(event(text), CFG)


@pytest.mark.parametrize("text", ["精看第二个视频", "精看这两个视频", "精看 https://example.org/media.mp4"])
def test_current_candidates_do_not_block(text):
    assert native.requested(event(text, key="wx_video"), CFG)


def test_identity_and_quote():
    assert not native.requested(event("精看", sender="guest"), CFG)
    assert not native.requested(event("精看", At(qq="other")), CFG)
    assert not native.requested(event("看看", Reply(id="1", message_str="精看")), CFG)
    ev = event("精看", room="")
    assert native.requested(ev, CFG)
    ev.get_sender_id = lambda: "guest"
    assert not native.requested(ev, CFG)


@pytest.fixture
def service(monkeypatch):
    cache = routes.VideoCache()
    api = Mock(side_effect=lambda path, *_: "已核对" + path.read_bytes().decode())
    monkeypatch.setattr(native, "analyze", api)
    monkeypatch.setattr(bridge, "find_star", AsyncMock(return_value=True))
    monkeypatch.setattr(bridge, "wx_proof", AsyncMock(return_value={"duration": 4}))
    monkeypatch.setattr(bridge, "_wx_media", lambda info, visual: (b"clip", None))
    yield NS(config=CFG, video_cache=cache, astrbot_context=NS(), api=api)
    cache.close()


async def inject(service, ev, req=None):
    req = req or NS(extra_user_content_parts=[])
    plugin = NS(_services=service, _inject_media=AsyncMock())
    plugin._inject_native = MediaSurfPlugin._inject_native.__get__(plugin)
    await MediaSurfPlugin.inject_video_discussion.__wrapped__(plugin, ev, req)
    return " ".join(getattr(p, "text", "") for p in req.extra_user_content_parts)


@pytest.mark.parametrize("key,part", [
    ("wx_video", Video(file="clip.mp4")), ("wx_video", File(name="clip.MP4")),
    ("wx_reply_video", Reply(id="2", chain=[File(name="clip.mp4")])),
])
async def test_wechat_current_or_quoted(service, key, part):
    ev = event("精看这个喵", part, key=key)
    ev.send, ev.plain_result, ev.is_at_or_wake_command = AsyncMock(), str, True
    req = NS(extra_user_content_parts=[])
    await bridge._attach_wx(service, ev, req, {})
    result = await inject(service, ev, req)
    assert "已核对clip" in result and "未能识别" not in result and "未取得" not in result
    assert not service.video_cache.entries
    await native.recent(service, ev)
    service.api.assert_called_once()
    ev.send.assert_not_awaited()


async def silent(service, mid, **kwargs):
    ev = event("", mid=mid, key="wx_video", **kwargs)
    ev.send, ev.plain_result, ev.is_at_or_wake_command = AsyncMock(), str, False
    await bridge.prepare_host_videos(service, ev)
    ev.send.assert_not_awaited()
    service.api.assert_not_called()


async def test_silent_then_mention(service):
    await silent(service, "1")
    await silent(service, "2", sender="guest")
    await silent(service, "3", room="another")
    ev = event("精看下这个视频，35秒那里说了啥喵", At(qq="bot"))
    assert "已核对clip" in await inject(service, ev)
    assert ev._media_surf_wx_target == ("1", "wx_video")
    service.api.assert_called_once()


@pytest.mark.parametrize("text,expected", [
    ("精看", "2"), ("精看这两个视频", "2"), ("精看第三条", None),
    ("精看最新", "2"), ("精看第一个", "1"), ("精看第2段视频", "2"),
])
async def test_selection(service, text, expected):
    await silent(service, "1")
    await silent(service, "2")
    ev = event(text)
    result = await inject(service, ev)
    if expected:
        service.api.assert_called_once()
        assert ev._media_surf_wx_target[0] == expected
    else:
        service.api.assert_not_called()
        assert "引用" in result


async def test_expired_and_retracted(service, monkeypatch):
    service.video_cache.clock = lambda: 0
    await silent(service, "1")
    service.video_cache.clock = lambda: 601
    assert "未取得" in await inject(service, event("精看"))
    await silent(service, "2")
    monkeypatch.setattr(bridge, "wx_proof", AsyncMock(return_value=None))
    assert "无法核实" in await inject(service, event("精看"))
    service.api.assert_not_called()


async def test_withdrawn_after_read(service, monkeypatch):
    await silent(service, "1")
    monkeypatch.setattr(bridge, "wx_proof", AsyncMock(side_effect=[{}, {}, None]))
    ev = event("精看")
    assert "已核对" not in await inject(service, ev)
    assert "已核对" not in await native.recent(service, ev)
    service.api.assert_called_once()


async def test_wx_free_fallback(service, monkeypatch):
    service.api.side_effect = TimeoutError()
    monkeypatch.setattr(routes, "find_ffmpeg", lambda: "test")
    monkeypatch.setattr(routes, "probe_local_video", AsyncMock(return_value=(4, True)))
    monkeypatch.setattr(routes.VideoPipeline, "_analyze", AsyncMock(return_value={"text": "常规资料"}))
    await silent(service, "1")
    result = await inject(service, event("精看"))
    assert "常规资料" in result and "回退" in result
    service.api.assert_called_once()


async def test_qq_mp4_and_selection(service, tmp_path):
    ev = event("精看", File(name="demo.MP4"), platform="demo")
    assert len((await event_videos(ev, CFG))[0]) == 1
    scope = await routes.conversation_video_scope(ev, None, use_turn=True)
    for name in ("one", "two"):
        path = tmp_path / (name + ".mp4")
        path.write_text(name)
        await service.video_cache.remember(scope, path)
    assert "未取得" in await inject(service, ev)
    assert "已核对two" in await inject(service, event("精看", platform="demo"))
    service.api.assert_called_once()
    service.api.reset_mock()
    ev = event("精看第一条视频", platform="demo")
    assert "已核对one" in await inject(service, ev)
    service.api.assert_called_once()


async def test_one_claim_and_no_background(service, tmp_path):
    path = tmp_path / "input.mp4"
    path.write_bytes(b"clip")
    ev = event("精看")
    await asyncio.gather(*(native.inspect(ev, CFG, path) for _ in range(2)))
    service.api.assert_called_once()
    assert not service.api.call_args.args[0].exists()


async def test_late_tool_keeps_runtime_authorization(service):
    ev = event("精看", sender="guest")
    tools = ToolSet([FunctionTool(name=name, parameters={}, description="", handler=None)
                     for name in ("video_native_inspect", "other")])
    ev._media_surf_video_request = NS(func_tool=tools)
    active = NS(context=NS(event=ev), tools=tools, messages=[])
    await MediaSurfPlugin.protect_video_evidence_reply(NS(_services=service), ev, active)
    assert list(active.tools.names()) == list(ev._media_surf_video_request.func_tool.names()) == ["video_native_inspect", "other"]
    assert "video_native_inspect" in tools.names()


@pytest.mark.parametrize("height", [360, 720, 1080])
def test_real_silent_transcode(tmp_path, height):
    if not native.media_tool("ffmpeg") or not native.media_tool("ffprobe"):
        pytest.skip("ffmpeg/ffprobe unavailable")
    src = tmp_path / "silent.mp4"
    native.run_media("ffmpeg", "-v", "error", "-f", "lavfi", "-i", f"color=blue:s={height*4//3}x{height}:d=1", "-an", src)
    out = native.prepare_video(src, tmp_path, max_height=720, max_mb=50)
    fmt, video, audio = native.probe(out)
    assert video["height"] == min(height, 720) and audio["codec_name"] == "aac" and float(fmt["duration"]) <= 2
    assert 0 < out.stat().st_size <= 20 * 1024**2

async def test_qq_pending_choice_retained_and_current_wins(service, monkeypatch):
    host = "data.plugins.astrbot_plugin_private_companion.astrbot_host."
    pending = ["first", "second"]
    sources = NS(key_from_context=lambda _: "scope", peek=lambda _: tuple(pending),
                 take=lambda _: pending.clear(), video_positions=lambda ev, **kw: [ev.get_messages()[1].name])
    loader = NS(fetch_native_video_bytes=AsyncMock(return_value=b"video"))
    for name, mod in {
        host + "core_reply_video_sources": sources,
        host + "video.fusion": NS(MAX_CORE_VIDEO_DOWNLOAD_BYTES=1000),
        host + "video.loader": loader,
        host + "video.openai_compat_video": NS(sanitize_video_error=str),
        "companion_v2.conversation.media.video.models": NS(MAX_VIDEOS=3),
    }.items():
        monkeypatch.setitem(sys.modules, name, mod)
    first = event("精看", platform="demo")
    await bridge._carried_video_sources(None, first, service)
    assert not pending and loader.fetch_native_video_bytes.await_args.args[0] == "second"
    pending.extend(["first", "second"])
    second = event("精看第二条", platform="demo")
    await bridge._carried_video_sources(None, second, service)
    assert not pending and loader.fetch_native_video_bytes.await_args.args[0] == "second"
    pending.append("previous")
    current = event("精看", File(name="current.mp4"), platform="demo")
    await bridge._carried_video_sources(None, current, service)
    assert loader.fetch_native_video_bytes.await_args.args[0] == "current.mp4"

async def test_wx_explicit_reply_wins(service):
    await silent(service, "1")
    await silent(service, "2")
    ev = event("精看", Reply(id="1"))
    assert "已核对" in await native.recent(service, ev)
    assert ev._media_surf_wx_target == ("1", "wx_video")
    service.api.assert_called_once()


async def test_wx_and_cached_latest(service, tmp_path):
    await silent(service, "1")
    ev = event("精看")
    scope = await routes.conversation_video_scope(ev, None, use_turn=True)
    path = tmp_path / "cached.mp4"
    path.write_bytes(b"other")
    await service.video_cache.remember(scope, path)
    assert "已核对other" in await inject(service, ev)
    service.api.assert_called_once()
    assert "已核对other" in await inject(service, event("精看最新"))


async def test_wx_rewatch_after_silence(service, monkeypatch):
    await silent(service, "1")
    ev = event("看看视频")
    pipe = routes.VideoPipeline(None, cache=service.video_cache, config=CFG)
    monkeypatch.setattr(routes, "slice_video", AsyncMock(return_value=True))
    monkeypatch.setattr(pipe, "describe", AsyncMock(return_value={"text": "按秒重看"}))
    ev.send, ev.plain_result, ev.is_at_or_wake_command = AsyncMock(), str, True
    assert "按秒重看" in await pipe.rewatch(ev, 0, 2)
    ev.send.assert_not_awaited()
    service.api.assert_not_called()
    assert "已核对" in await inject(service, event("精看"))
    service.api.assert_called_once()


@pytest.mark.parametrize("field", ["group_id", "self_id", "message_id"])
async def test_bridge_must_match_room_account_message(field):
    ev = event("精看")
    proof = dict(ev.message_obj.raw_message, wx_video={"duration": 3})
    ev.bot = NS(call_action=AsyncMock(return_value=proof))
    assert await bridge.wx_proof(ev, "1", "wx_video") == {"duration": 3}
    proof[field] = "another"
    assert await bridge.wx_proof(ev, "1", "wx_video") is None


@pytest.mark.parametrize("failure", [False, True])
@pytest.mark.parametrize("tokens", [-1, 0, 1200])
def test_hosted_result_and_expiration(monkeypatch, tmp_path, failure, tokens):
    from dataclasses import replace
    config = replace(CFG, native_video_max_output_tokens=tokens)
    src = tmp_path / "clip.mp4"
    src.write_bytes(b"video")
    monkeypatch.setattr(native, "prepare_video", lambda *a, **kw: src)
    monkeypatch.setattr(native, "credentials", lambda _: ("", None))
    usage = Mock()
    monkeypatch.setattr(native, "record_usage", usage)
    client = MagicMock()
    client.__enter__.return_value = client
    monkeypatch.setattr(native.httpx, "Client", lambda **kwargs: client)

    def response(payload):
        return NS(raise_for_status=lambda: NS(json=lambda: payload))

    result = {"status": "completed", "usage": {"input_tokens": 4, "output_tokens": 1}, "output": [
        {"type": "video_read_call", "status": "completed"},
        {"type": "video_read_call_output", "output": "unavailable" if failure else {"frames": [{}]}},
        {"type": "message", "content": [{"type": "output_text", "text": "完成"}]},
    ]}
    client.post.side_effect = [response({"id": "sample"}), response(result)]
    client.delete.return_value = response({"deleted": True})
    if failure:
        with pytest.raises(ValueError):
            native.analyze(src, "精看", config, Event())
    else:
        assert native.analyze(src, "精看", config, Event()) == "完成"
    assert client.post.call_args_list[0].kwargs["data"]["expires_after[seconds]"] == "3600"
    body = client.post.call_args_list[1].kwargs["json"]
    if tokens > 0:
        assert body["max_output_tokens"] == tokens
    else:
        assert "max_output_tokens" not in body
    assert client.post.call_args_list[1].kwargs["timeout"] == 420
    client.delete.assert_called_once()
    usage.assert_called_once()


def test_stream_duration_and_rotated_input(monkeypatch, tmp_path):
    path = tmp_path / "clip.mp4"
    path.write_bytes(b"video")
    video = dict(height=360, codec_name="h264", duration=181, side_data_list=[{"rotation": 90}])
    monkeypatch.setattr(native, "probe", lambda _: (
        dict(duration=4, format_name="mp4"), video, dict(codec_name="aac")))
    with pytest.raises(native.TooLong):
        native.prepare_video(path, tmp_path, max_sec=180)
    video.update(duration=4)
    monkeypatch.setattr(native, "run_media", lambda *a: Path(a[-1]).write_bytes(b"converted"))
    assert native.prepare_video(path, tmp_path).read_bytes() == b"converted"


async def test_companion_final_state(service, monkeypatch):
    state = Mock()
    host = "data.plugins.astrbot_plugin_private_companion.astrbot_host."
    monkeypatch.setitem(sys.modules, host + "core_reply_perception", NS(rewrite_core_reply_video_state=state))
    ev = event("精看", key="wx_reply_video")
    ev._media_surf_companion_video = True
    req = NS(extra_user_content_parts=[])
    await bridge._attach_wx(service, ev, req, {})
    text = await inject(service, ev, req)
    assert text.startswith("<companion_video_native_summary>")
    state.assert_called_once_with(req)

async def test_scene_ordinal_is_not_a_video_selection(service):
    await silent(service, "1")
    await silent(service, "2")
    ev = event("精看下第二个镜头里的人")
    assert "已核对" in await inject(service, ev)
    assert ev._media_surf_wx_target[0] == "2"
    service.api.assert_called_once()


@pytest.mark.parametrize("seconds", [0, None])
def test_upload_boundary_and_compression(monkeypatch, tmp_path, seconds):
    cfg = PluginConfig.from_mapping({"discussion": {"native_video_max_sec": seconds}})
    assert (cfg.native_video_max_sec, cfg.native_video_max_mb, cfg.native_video_max_output_tokens) == (0, 512, 0)
    src = tmp_path / "movie.mp4"
    src.write_bytes(b"original")
    monkeypatch.setattr(native, "probe", lambda _: (
        dict(duration=1200, format_name="mp4"), dict(height=720, codec_name="h264"), dict(codec_name="aac")))
    stat = Path.stat
    size = 512_000_000
    monkeypatch.setattr(Path, "stat", lambda p, **kw: NS(st_size=size) if p == src else stat(p, **kw))
    assert native.prepare_video(src, tmp_path, max_sec=seconds) == src
    size += 1
    def encode(*args):
        assert int(args[args.index("-maxrate") + 1][:-1]) < 3400
        Path(args[-1]).write_bytes(b"compressed")
    monkeypatch.setattr(native, "run_media", encode)
    assert native.prepare_video(src, tmp_path, max_mb=999).read_bytes() == b"compressed"


async def test_oversize_falls_back_before_upload(monkeypatch, tmp_path):
    from dataclasses import replace
    src = tmp_path / "movie.mp4"
    src.write_bytes(b"x" * 1_000_001)
    ev = event("精看", room="")
    cfg = replace(CFG, native_video_max_mb=1)
    ev._native_instruction = "精看"
    monkeypatch.setattr(native, "probe", lambda _: (
        dict(duration=10, format_name="mp4"), dict(height=720, codec_name="h264"), dict(codec_name="aac")))
    encode = Mock(side_effect=lambda *args: Path(args[-1]).write_bytes(src.read_bytes()))
    client = Mock()
    monkeypatch.setattr(native, "run_media", encode)
    monkeypatch.setattr(native, "credentials", client)
    assert not await native.inspect(ev, cfg, src)
    assert "回退" in ev._native_notice
    encode.assert_called_once()
    client.assert_not_called()


async def test_wx_notes_are_checked_each_turn_and_bound_to_cid(service, monkeypatch):
    await silent(service, "1")
    assert "已核对" in await inject(service, event("精看"))
    for text, expected in (("然后呢", "已核对"), ("好哦", "当前视频")):
        ev = event(text)
        req = NS(extra_user_content_parts=[])
        recent = bridge._wx_followup(service.video_cache, ev)
        assert recent
        await bridge._attach_wx(service, ev, req, {}, text, recent)
        assert expected in req.extra_user_content_parts[-1].text
    service.api.assert_called_once()
    new = event("然后呢")
    new._media_surf_turn_cid = "new"
    assert not bridge._wx_followup(service.video_cache, new)


@pytest.mark.parametrize("withdrawn", [True, False])
async def test_wx_receipt_rechecks_before_send(service, monkeypatch, withdrawn):
    from dataclasses import replace
    service.config = replace(CFG, video_ack_delay_ms=50)
    ev = event("精看这个喵", Video(file="clip.mp4"), room="", key="wx_video")
    ev.send, ev.plain_result, ev.is_at_or_wake_command = AsyncMock(), str, True
    proof = {"duration": 4}
    checks = AsyncMock(side_effect=[proof, proof, None if withdrawn else proof, proof])
    monkeypatch.setattr(bridge, "wx_proof", checks)
    def read(*args):
        import time
        time.sleep(.25)
        return "done"
    service.api.side_effect = read
    await bridge._attach_wx(service, ev, NS(extra_user_content_parts=[]), {})
    assert checks.await_count == 4
    assert ev.send.await_count == int(not withdrawn)
