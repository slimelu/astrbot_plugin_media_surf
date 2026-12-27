"""Offline integration tests for conversation routing, quota, evidence and delivery."""
import asyncio
import io
import json
import sys
from dataclasses import replace
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, Mock, MagicMock

import httpx
import pytest
from PIL import Image
from astrbot.core.message.components import Plain, Reply, Video

from astrbot_plugin_media_surf.media import (
    bilibili_evidence as bili, companion_bridge as bridge, discussion, generic_video,
    native_video as native, overseas_router, overseas_video, timeline, video_evidence as evidence,
    video_routes as routes, visual, xhs_source,
)
from astrbot_plugin_media_surf.media.access.control import is_allowed, is_auto_read_allowed
from astrbot_plugin_media_surf.media.core.config import PluginConfig
from astrbot_plugin_media_surf.media.discussion_cache import DiscussionCache
from astrbot_plugin_media_surf.media.tools import registry

CFG = PluginConfig(enable_native_video_api=True, owner_qq_umo="demo:FriendMessage:owner", native_video_model="test-vision-model")
ROOM = "demo:GroupMessage:room"
SCOPE = ROOM + "\nturn"


def event(text="", sender="owner", extra=()):
    messages = [Plain(text), *extra]
    data = {}
    ev = NS(unified_msg_origin=ROOM, get_sender_id=lambda: sender, message_str=text, get_group_id=lambda: "room",
            is_private_chat=lambda: False, get_messages=lambda: messages, is_stopped=lambda: False,
            get_extra=data.get, set_extra=data.__setitem__, _media_surf_turn_cid="turn",
            message_obj=NS(message=messages, message_id="1", raw_message={}))
    native.capture(ev, CFG)
    return ev


@pytest.fixture
def service(tmp_path):
    manager = NS(get_curr_conversation_id=AsyncMock(return_value="turn"))
    svc = NS(config=CFG, data_dir=tmp_path, video_cache=routes.VideoCache(),
             astrbot_context=NS(conversation_manager=manager))
    svc.discussion = discussion.VideoDiscussion(svc)
    svc.video_cache.discussion = svc.discussion
    svc.pipe = routes.VideoPipeline(svc.astrbot_context, cache=svc.video_cache, config=lambda: svc.config)
    yield svc
    svc.video_cache.close()


def clip(n, **kw):
    return dict(title=f"片子{n}", text=f"对白{n}", source_key=str(n), basis="platform_subtitle",
                validation_version=1, duration=140, segments=[dict(start=72, end=74, text=f"台词{n}")], **kw)


@pytest.mark.parametrize("raw, expected", [(None, 20), (-1, 20), (False, 20), (0, 0), ("3", 3)])
def test_limits(raw, expected):
    config = PluginConfig.from_mapping({"discussion": {"native_video_daily_limit": raw}})
    assert config.native_video_daily_limit == expected
    assert config.rewatch_ttl_minutes == 360 and routes.VideoCache().ttl == 21600
    assert (config.native_video_max_sec, config.native_video_max_mb, config.native_video_max_output_tokens) == (0, 512, 0)
    assert PluginConfig.from_mapping({"discussion": {"rewatch_ttl_minutes": 30}}).rewatch_ttl_minutes == 30


async def test_quota_concurrent_and_rollover(tmp_path):
    (tmp_path / "plugin_data" / "astrbot_plugin_media_surf").mkdir(parents=True)
    def reserve():
        return native.reserve_call(3, day="2026-01-01")
    assert sum(await asyncio.gather(*(asyncio.to_thread(reserve) for _ in range(15)))) == 3
    assert not reserve()
    assert native.reserve_call(3, day="2026-01-02")
    assert all(native.reserve_call(0) for _ in range(12))


async def test_paid_timeline_roundtrip(service, tmp_path, monkeypatch):
    svc = service
    svc.config = replace(CFG, native_video_daily_limit=1)
    src = tmp_path / "video.mp4"
    src.write_bytes(b"sample")
    answer = "[00:04] 入场｜你好｜兴奋｜BGM/音效 鼓｜蓝衣\n[01:20] 落幕｜晚安｜平静｜风声｜星空"
    calls = []

    def respond(request):
        calls.append((request.method, request.url.path))
        if request.method == "DELETE":
            return httpx.Response(200, json={"deleted": True})
        if request.url.path == "/v1/files":
            return httpx.Response(200, json={"id": "demo"})
        return httpx.Response(200, json={"status": "completed", "output": [
            {"type": "video_read_call"}, {"type": "message", "content": [{"type": "output_text", "text": answer}]},
        ]})

    # Keep the actual quota reservation inside analyze, before the first upload.
    client = httpx.Client
    monkeypatch.setattr(native, "prepare_video", lambda path, *args, **kw: path)
    monkeypatch.setattr(native, "credentials", lambda cfg: ("fixture", None))
    monkeypatch.setattr(native, "record_usage", Mock())
    monkeypatch.setattr(native.httpx, "Client", lambda **kw: client(transport=httpx.MockTransport(respond), **kw))
    ev = event("这个人的衣服能不能给我精看清楚")
    result = await svc.pipe.describe(src, event=ev, native_current=True, source_probe=(90, True))
    assert result["ref"] and result["text"] == answer
    stored = DiscussionCache(svc)._sessions[SCOPE][-1]
    assert stored["video_ref"] == result["ref"] and stored["sender_only"]
    assert len(stored["frame_index"]) == 2
    req = NS(extra_user_content_parts=[])
    await svc.discussion.inject(event("最后发生了什么"), req)
    assert "星空" in req.extra_user_content_parts[0].text and "蓝衣" not in req.extra_user_content_parts[0].text
    assert "配额" in await native.recent(svc, event("精看"))
    assert "仅限" in await native.recent(svc, event("不用精看"), tool=True)
    assert calls == [("POST", "/v1/files"), ("POST", "/v1/responses"), ("DELETE", "/v1/files/demo")]


async def test_owner_tool_no_magic_prefix(service, tmp_path, monkeypatch):
    src = tmp_path / "input.mp4"
    src.write_bytes(b"test")
    await service.video_cache.remember(SCOPE+"\nowner", src)
    api = Mock(return_value="查到")
    monkeypatch.setattr(native, "analyze", api)
    assert "查到" in await native.recent(service, event("核对一下男主衣服的颜色"), tool=True)
    for ev in (event("看看", "guest"), event("精看费用怎么算"), event("别精看了")):
        assert "仅限" in await native.recent(service, ev, tool=True)
    api.assert_called_once()


async def test_group_cache_persist_compare_and_privacy(service):
    handler = service.discussion
    for n in range(10):
        await handler.remember(SCOPE, clip(n), sender_id="a")
    rows = DiscussionCache(service)._sessions[SCOPE]
    assert len(rows) == 8 and rows[0]["title"] == "片子2"
    for key in ("used_login", "requires_owner_private", "sender_only", "douyin_owner_read", "native_summary"):
        private = dict(rows[-1], **{key: True}, title="隐藏")
        chosen, _ = handler._select_records("这几条视频横评", [*rows, private], sender="b")
        assert len(chosen) == 8 and all(r["title"] != "隐藏" for r in chosen)
    await handler.remember(SCOPE, clip(11, used_login=True), sender_id="a")
    req = NS(extra_user_content_parts=[])
    await handler.inject(event("1分12秒说什么", "b"), req)
    assert "台词9" in req.extra_user_content_parts[-1].text and "台词11" not in req.extra_user_content_parts[-1].text
    req.extra_user_content_parts.clear()
    await handler.inject(event("随便聊聊", "b"), req)
    assert "当前视频" in req.extra_user_content_parts[0].text and len(req.extra_user_content_parts[0].text) < 120
    assert "片子11" not in req.extra_user_content_parts[0].text


async def test_late_result_never_replaces_newer_turn(service):
    d = service.discussion
    await d.remember(SCOPE, clip(1), sender_id="a", turn_order=12)
    await d.remember(SCOPE, dict(clip(1), text="旧"), sender_id="a", turn_order=11)
    assert d._sessions[SCOPE][-1]["text"] == "对白1"


@pytest.mark.parametrize("query", ["01:12", "1分12秒", "第72秒", "找台词晚霞", "找画面“晚霞”"])
def test_local_window(query):
    record = clip(1, frame_index=timeline.observations("[01:12] 晚霞\n[02:10] 片尾"))
    result = timeline.window(record, query)
    assert "晚霞" in result and "台词1" in result and "片尾" not in result
    assert "片尾" in timeline.window(record, "结尾")
    assert timeline.time_point("片头") == 0


async def test_notes_preserve_long_timeline(service):
    record = clip(1)
    record["segments"] = [dict(start=i, end=i+1, text="字"*190) for i in range(130)]
    record["text"] = "字"*24700
    await service.discussion.prepare_text(record)
    assert record["viewing_notes"] and len(record["raw_segments"]) == 130
    assert "[02:09]" in timeline.window(record, "最后")


def test_alignment_and_chapters():
    frames = [dict(timestamp=n*10, observation=f"镜头{n}") for n in range(10)]
    rendered = timeline.render_timeline([dict(start=94, end=95, text="对白")], frames)
    assert "镜头9" in rendered and "对白" in rendered
    top, guide = timeline.chapter_guide([dict(start=20, end=40, text="[疑似商业推广段 已折叠]")],
                                       ["01:00 神奇的反转"], [60, 90, 120, 150, 180, 210], [9])
    assert len(top) == 5 and all(word in guide for word in ("神奇的反转", "恰饭跳过", "正片", "场景切换"))


async def test_sparse_full_duration(service, tmp_path, monkeypatch):
    samples = evidence._sample_times(3000, [], peaks=[2400])
    assert samples[0] == 0 and samples[-1] > 2999 and sum(abs(t-2400) <= 3 for t in samples) >= 3
    src = tmp_path / "input.mp4"
    src.write_bytes(b"sample")
    monkeypatch.setattr(routes, "find_ffmpeg", lambda: "ffmpeg")
    analyze = AsyncMock(return_value=dict(text="分镜", transcript="", sample_times=samples))
    monkeypatch.setattr(service.pipe, "_analyze", analyze)
    result = await service.pipe.describe(src, event=event(), source_probe=(3000, False), max_duration=120,
                                         allow_truncate=True)
    assert "49:59" in result["text"] and analyze.await_args.args[0] == src


@pytest.mark.parametrize("empty", [True, False])
async def test_music_chunk_and_speech_fallback(monkeypatch, tmp_path, empty):
    monkeypatch.setattr(evidence, "find_ffmpeg", lambda: "ffmpeg")
    monkeypatch.setattr(evidence, "_audio_file", AsyncMock(return_value=True))
    sense = AsyncMock(side_effect=["", "" if empty else "有效对白"])
    bcut = AsyncMock(return_value="后备内容")
    text = await evidence.transcribe_video(tmp_path/"video.mp4", probe=(60, True), sensevoice=sense, bcut=bcut)
    assert ("后备内容" if empty else "有效对白") in text
    assert bcut.await_count == int(empty)


async def test_late_subtitles_keep_identity(service, monkeypatch):
    info = NS(raw={"cid": 1}, duration=600, bvid="BV1234567890", url="https://www.bilibili.com")
    tracks = [dict(lan="zh", subtitle_url="https://i.hdslb.com/sub")]
    service.http_client = NS(request_json=AsyncMock(return_value=dict(
        data=dict(bvid=info.bvid, cid=1, subtitle={"subtitles": tracks}))))
    session = MagicMock()
    session.__aenter__.return_value = MagicMock()
    session.__aenter__.return_value.get.return_value.__aenter__.return_value.status = 200
    monkeypatch.setattr(bili, "direct_session", lambda: session)
    monkeypatch.setattr(bili, "read_json", AsyncMock(return_value=dict(body=[{"from":300, "to":306, "content":"对白"}])))
    validate = Mock(wraps=bili.validate_transcript)
    monkeypatch.setattr(bili, "validate_transcript", validate)
    text, basis, rows = await service.discussion.bilibili._read_transcript(info)
    assert text == "对白" and basis == "platform_subtitle" and rows[0]["start"] == 300
    validate.assert_called_once()


async def test_youtube_autocaption_and_stream(monkeypatch):
    url = "https://www.youtube.com/watch?v=abcdefghijk"
    formats = [dict(url=f"https://a.googlevideo.com/{h}.mp4", ext="mp4", height=h) for h in [360, 1080, 720]]
    info = dict(id="abcdefghijk", formats=formats, duration=100, automatic_captions={"ja": [dict(ext="json3", url=url)]})
    monkeypatch.setattr(overseas_video, "metadata", AsyncMock(return_value=info))
    monkeypatch.setattr(overseas_video, "get", AsyncMock(return_value=json.dumps(
        dict(events=[dict(tStartMs=3000, dDurationMs=2200, segs=[dict(utf8="こんにちは")])])).encode()))
    read = AsyncMock(return_value=dict(text="[00:03] 画面"))
    monkeypatch.setattr(overseas_video, "evidence", read)
    result = await overseas_router.read(url, pipeline=object())
    assert result["text"] == "こんにちは" and result["segments"][0]["start"] == 3
    assert result["segments"][0]["end"] == 5.2
    assert read.await_args.args[1][0][0].endswith("720.mp4")


async def test_hls_single_level_with_budget(tmp_path, monkeypatch):
    root = "https://a.googlevideo.com/"
    master = b"#EXTM3U\n#EXT-X-STREAM-INF:RESOLUTION=640x360\nlow\n#EXT-X-STREAM-INF:RESOLUTION=1280x720\nhigh"
    child = b"#EXTM3U\nseg.ts\n#EXT-X-ENDLIST"
    get = AsyncMock(side_effect=[(master, root), (child, root), 12])
    monkeypatch.setattr(overseas_video, "get", get)
    assert await overseas_video.download((root, True), ("googlevideo.com",), tmp_path/"video", 100) == 88
    assert get.await_args_list[1].args[0] == root+"high"
    get.side_effect = [(master.replace(b"high", b"https://localhost/file"), root)]
    with pytest.raises(ValueError):
        await overseas_video.download((root, True), ("googlevideo.com",), tmp_path/"other", 100)


async def test_xhs_h265_720(tmp_path, monkeypatch):
    source = xhs_source.XhsSource(tmp_path, lambda: CFG)
    code = "a"*24
    def track(height):
        return dict(height=height, duration=6000, size=height, masterUrl=f"https://a.xhscdn.com/{height}.mp4")
    note = dict(noteId=code, title="样例", type="video", video={"media":{"stream":{
        "h264":[track(360)], "h265":[track(720),track(1080)]}}})
    state = {"note":{"noteDetailMap":{code:{"note":note}}}}
    page = "window.__INITIAL_STATE__="+json.dumps(state)+"</script>"
    monkeypatch.setattr(source, "_fetch", AsyncMock(return_value=(200, {}, page)))
    result = await source.read("https://www.xiaohongshu.com/explore/"+code)
    assert result["media_url"].endswith("720.mp4")


async def test_public_player_with_login_box(monkeypatch, tmp_path):
    page = '请先登录<input type="password"><video src="/movie.mp4"></video>'
    download = AsyncMock(side_effect=[("https://example.org/", page), None])
    monkeypatch.setattr(generic_video, "download", download)
    assert await generic_video.fetch("https://example.org/", tmp_path/"video", False)
    assert download.await_args.args[0] == "https://example.org/movie.mp4"


async def test_bridge_denied_before_strip(service, monkeypatch):
    monkeypatch.setattr(bridge, "_services", service)
    service.config = replace(CFG, allowed_groups=("elsewhere",))
    assert not is_allowed(ROOM, config=service.config) and not is_auto_read_allowed(ROOM, config=service.config)
    ev = event()
    strip = Mock()
    monkeypatch.setattr(bridge, "strip_video_media", strip)
    await bridge.attach_request_videos(None, ev, NS(), extra_key="key")
    assert not getattr(ev, "_media_surf_companion_video", False)
    strip.assert_not_called()


@pytest.mark.parametrize("quoted", [False, True])
async def test_bridge_no_stale_fallback(service, monkeypatch, quoted):
    host = "data.plugins.astrbot_plugin_private_companion.astrbot_host."
    monkeypatch.setattr(bridge, "_services", service)
    monkeypatch.setattr(bridge, "_video_settings", lambda *a: dict(video_understanding_enabled=True))
    monkeypatch.setitem(sys.modules, "companion_v2.conversation.media.understanding", NS(media_scope_enabled=lambda *a: True))
    monkeypatch.setitem(sys.modules, host+"core_reply_perception", NS(extract_video_question=lambda *a: "",
        neutralize_video_placeholder=Mock(), video_placeholders=lambda _: [NS(quoted=quoted, part=None)],
        video_request_state=lambda _: "pending"))
    monkeypatch.setitem(sys.modules, host+"core_reply_video_sources", NS(file_is_video=lambda _: False))
    monkeypatch.setattr(bridge, "_request_video_sources", AsyncMock(return_value=([], [])))
    carried = AsyncMock()
    monkeypatch.setattr(bridge, "_carried_video_sources", carried)
    ev = event(extra=[Reply(id="2", chain=[Video(file="demo")])] if quoted else [Video(file="demo")])
    ev.set_extra("key", dict(prepared=dict(context=NS(scope=NS(kind=NS(value="group"))))))
    req = NS(extra_user_content_parts=[])
    await bridge.attach_request_videos(None, ev, req, extra_key="key")
    carried.assert_not_awaited()
    assert ev._media_surf_current_failed and "未能读取" in req.extra_user_content_parts[-1].text


async def test_frame_real_ffmpeg_and_isolation(service, tmp_path, monkeypatch):
    if not (native.media_tool("ffmpeg") and native.media_tool("ffprobe")):
        pytest.skip("ffmpeg unavailable")
    src = tmp_path / "sample.mp4"
    native.run_media("ffmpeg", "-v", "error", "-f", "lavfi", "-i", "testsrc2=size=1280x720:duration=1", "-an", src)
    ref = await service.video_cache.remember(SCOPE+"\nowner", src)
    deliver = AsyncMock(return_value=True)
    monkeypatch.setattr(registry, "send_video_image", deliver)
    assert "已发送" not in await service.pipe.send_frame(event("请截图",sender="other"), "00:00", ref)
    assert "已发送" not in await service.pipe.send_frame(event("请截图"), "00:00", "../sample.mp4")
    deliver.assert_not_awaited()
    ev = event("截帧")
    result = await asyncio.gather(*(service.pipe.send_frame(ev, "00:00", ref) for _ in range(2)))
    assert sum("已发送" in text for text in result) == 1
    deliver.assert_awaited_once()
    assert Image.open(io.BytesIO(deliver.await_args.args[1])).size == (1280, 720)


@pytest.mark.parametrize("change", ["permission", "conversation", "clear", "path"])
async def test_frame_recheck(service, tmp_path, monkeypatch, change):
    src = tmp_path/"clip.mp4"
    src.write_bytes(b"video")
    cache = service.video_cache
    ref = await cache.remember(SCOPE+"\nowner", src)
    cache.entries[ref] = replace(cache.entries[ref], peaks=(7,))
    if change == "path":
        cache.entries[ref] = replace(cache.entries[ref], path=src)
    async def decode(path, out, at):
        assert at == 7
        if change == "permission":
            service.config = replace(CFG, allowed_groups=("elsewhere",))
        if change == "conversation":
            service.astrbot_context.conversation_manager.get_curr_conversation_id.return_value = "different"
        if change == "clear":
            await cache.clear()
        out.write_bytes(b"image")
        return True
    monkeypatch.setattr(routes, "hd_frame", decode)
    deliver = AsyncMock(return_value=True)
    monkeypatch.setattr(registry, "send_video_image", deliver)
    await service.pipe.send_frame(event("截帧"), video_ref=ref)
    deliver.assert_not_awaited()

async def test_bili_current_playback_priority(service, tmp_path, monkeypatch):
    reader = visual.VideoVisualEvidence(service)
    monkeypatch.setattr(visual, "find_ffmpeg", lambda: __file__)
    service.http_client = object()
    tracks = [dict(mimeType="video/mp4", height=h, bandwidth=500000, baseUrl=f"https://a.bilivideo.com/{h}")
              for h in (360, 720, 1080)]
    monkeypatch.setattr(visual, "get_video_playback",
                        AsyncMock(return_value={"data":{"timelength":8000, "dash":{"video":tracks}}}))
    async def fetch(urls, dest, bvid):
        assert urls[0].endswith("720")
        dest.write_bytes(b"new")
    monkeypatch.setattr(reader, "_download", fetch)
    monkeypatch.setattr(reader, "probe_local", AsyncMock(return_value=(8, False)))
    api = Mock(side_effect=lambda path, *_: "[00:02] " + path.read_bytes().decode())
    monkeypatch.setattr(native, "analyze", api)
    info = NS(bvid="BV1234567890", raw={"cid":1}, duration=8)
    result = await reader.read(info.bvid, info, umo=ROOM, event=event("精看这段"))
    assert result["visual_text"] == "[00:02] new" and result["route"] == "native_inspect"
    api.assert_called_once()


@pytest.mark.parametrize("destination", [
    "https://edge.yirujs.com:4483/media", "https://127.0.0.1:8082/x",
    "https://10.1.2.3/x", "https://192.168.1.1/x", "https://[::1]/x",
    "https://192.0.2.1/x", "http://edge.yirujs.com/x", "https://u:p@edge.yirujs.com/x", "https://@edge.yirujs.com/x",
])
async def test_bili_redirect_policy(destination, tmp_path, monkeypatch):
    start = "https://edge.bilivideo.com:8082/media"
    redirect = MagicMock(status=302, headers={"Location": destination})
    final = MagicMock(status=200, headers={}, content_length=3)

    async def chunks(size):
        yield b"mp4"

    final.content.iter_chunked = chunks
    session = MagicMock()
    session.__aenter__.return_value = session
    session.get.side_effect = [MagicMock(__aenter__=AsyncMock(return_value=r)) for r in (redirect, final)]
    monkeypatch.setattr(visual.aiohttp, "ClientSession", Mock(return_value=session))
    monkeypatch.setattr(visual.aiohttp, "TCPConnector", Mock())
    reader = visual.VideoVisualEvidence(None)
    path = tmp_path / "source.mp4"
    if destination.startswith("https://edge."):
        await reader._download([start], path, "BV1234567890")
        assert path.read_bytes() == b"mp4"
        assert [str(call.args[0]) for call in session.get.call_args_list] == [start, destination]
    else:
        with pytest.raises(visual.VisualReadError):
            visual._checked_cdn_url(destination)
        with pytest.raises(visual.VisualReadError):
            await reader._download([start], path, "BV1234567890")
        assert session.get.call_count == 1 and not path.exists()


async def test_bili_reject_mixed_dns(monkeypatch):
    from astrbot_plugin_media_surf.media.public_http import PublicResolver
    monkeypatch.setattr(visual.aiohttp.resolver.ThreadedResolver, "resolve",
                        AsyncMock(return_value=[{"host": "8.8.8.8"}, {"host": "10.0.0.1"}]))
    with pytest.raises(visual.VisualReadError, match="nonpublic_media_address"):
        await PublicResolver(visual.VisualReadError).resolve("edge.yirujs.com", 4483)


async def test_bili_avc_and_safe_reason(service, monkeypatch):
    service.http_client = object()
    reader = visual.VideoVisualEvidence(service)
    monkeypatch.setattr(visual, "find_ffmpeg", lambda: __file__)
    tracks = [dict(mimeType="video/mp4", height=h, bandwidth=b, codecs=c,
                   baseUrl=f"https://edge.yirujs.com:4483/{h}/{c}")
              for h, b, c in [(720, 100, "av01"), (720, 200, "hev1"), (1080, 300, "avc1"),
                              (480, 400, "avc1.64001f")]]
    monkeypatch.setattr(visual, "get_video_playback",
                        AsyncMock(return_value={"data": {"timelength": 8000, "dash": {"video": tracks}}}))
    log = Mock()
    monkeypatch.setattr(visual, "logger", log)
    for message, expected in [("nonpublic_media_address", "nonpublic_media_address"),
                              ("https://invalid.example/?signature=hidden", "VisualReadError")]:
        fetch = AsyncMock(side_effect=visual.VisualReadError(message))
        monkeypatch.setattr(reader, "_download", fetch)
        async with reader._playback("BV1234567890", "1", 8, True, False, False):
            pass
        assert fetch.await_args.args[0][0].endswith("/480/avc1.64001f")
        log.warning.assert_called_with("Bilibili track=%s reason=%s", "video", expected)
    assert "hidden" not in str(log.mock_calls)


async def test_multiple_links_latest(service, monkeypatch):
    d = service.discussion
    ev = event("BV1234567890 BV1234567891")
    read = AsyncMock(return_value=dict(clip(2), bvid="BV1234567891"))
    monkeypatch.setattr(d, "read_video", read)
    monkeypatch.setattr(d.bilibili, "resolve_reference", AsyncMock(side_effect=lambda x: x))
    req = NS(extra_user_content_parts=[])
    await d.inject(ev, req)
    assert read.await_args.args[0] == "BV1234567891" and "还有另外 1 条" in req.extra_user_content_parts[-1].text


async def test_ocr_fullscreen_and_legacy(tmp_path, monkeypatch):
    from astrbot_plugin_media_surf.media import xhs_ocr
    async def fake_ffmpeg(_, args, **kw):
        from pathlib import Path
        Path(args[-1].replace("%04d", "0001")).write_bytes(b"test")
        return b"pts_time:0.25 "
    monkeypatch.setattr(xhs_ocr, "_run_ocr_worker", AsyncMock(return_value=b'{"frames":[{"index":1,"text":"ppt"}]}'))
    for full in (True, False):
        result = await xhs_ocr.read_screen_subtitles(tmp_path/"clip.mp4", tmp_path, 10, "ffmpeg", fake_ffmpeg,
                                                     full_screen=full)
        assert result["text"] == "ppt" and result["region"] == ("full_screen" if full else "lower_40_percent")


async def test_cache_ttl_and_eviction(tmp_path):
    cache = routes.VideoCache(clock=lambda: 0)
    path = tmp_path/"input.mp4"
    path.write_bytes(b"clip")
    try:
        refs = [await cache.remember("turn", path) for _ in range(9)]
        assert not cache.resolve("turn", refs[0]) and len(cache.entries) == 8
        cache.clock = lambda: 21599
        assert cache.resolve("turn")
        cache.clock = lambda: 21600
        assert not cache.resolve("turn") and not cache.entries
    finally:
        cache.close()


@pytest.mark.parametrize("text", ["精看先不用了", "精看太贵了", "精看要花钱吗", "别用原生视频看", "精看画面，收费吗"])
def test_owner_veto(text):
    assert not native.requested(event(text), CFG)


async def test_completion_order_and_selected_frame(service, tmp_path, monkeypatch):
    d, cache = service.discussion, service.video_cache
    older, newer = event(), event()
    first, second = d.turn_order(older), d.turn_order(newer)
    src = tmp_path / "video.mp4"
    src.write_bytes(b"newer")
    new = await cache.remember(SCOPE+"\nowner", src, key=(2,), order=second)
    src.write_bytes(b"older")
    old = await cache.remember(SCOPE+"\nowner", src, key=(1,), order=first)
    await cache.remember(SCOPE+"\nowner", src, key=(1,), order=first-1)
    assert cache.resolve(SCOPE+"\nowner").ref == new
    await d.remember(SCOPE, clip(2, video_ref=new), sender_id="owner", turn_order=second)
    await d.remember(SCOPE, clip(1, video_ref=old), sender_id="owner", turn_order=first)
    ev = event("第一条视频截帧给我")
    await d.inject(ev, NS(extra_user_content_parts=[]))
    assert ev._media_surf_focus_ref == old
    async def decode(path, out, at):
        out.write_bytes(path.read_bytes())
        return True
    monkeypatch.setattr(routes, "hd_frame", decode)
    deliver = AsyncMock(return_value=True)
    monkeypatch.setattr(registry, "send_video_image", deliver)
    outcome = await service.pipe.send_frame(ev, "00:00")
    assert "已发送" in outcome, outcome
    assert deliver.await_args.args[1] == b"older"
    await d.remember(SCOPE, clip(3), sender_id="guest")
    ev = event("把那一帧截给我")
    await d.inject(ev, NS(extra_user_content_parts=[]))
    assert ev._media_surf_other_sender
    await service.pipe.send_frame(ev, "00:00")
    await service.pipe.send_frame(event("别截图"), "00:00")
    await service.pipe.send_frame(event("聊聊天"), "00:00")
    deliver.assert_awaited_once()


async def test_expired_video_not_available_for_explicit_lookup(service):
    import time
    d = service.discussion
    await d.remember(SCOPE, clip(3, read_at=time.time()-21601), sender_id="guest")
    d._prune()
    assert SCOPE not in d._sessions


async def test_forward_latest_over_limit(service, monkeypatch):
    ev = event()
    analyzer = AsyncMock(return_value="有效观察" * 100)
    bridge.set_forward_video_analyzer(ev, analyzer)
    monkeypatch.setattr(bridge, "_services", service)
    monkeypatch.setattr(bridge, "_forward_video_locator", lambda value: value)
    forward = bridge.ForwardVideos(ev)
    text = " ".join(forward.record(str(i)) for i in range(5))
    assert await forward.describe()
    result = forward.render(text)
    assert "<video-" not in result and "另外 4 条" in result and result.count("有效观察") == 100
    analyzer.assert_awaited_once_with("4")


async def test_media_service_close_and_reopen(tmp_path):
    from astrbot_plugin_media_surf.media.services import MediaSurfServices
    for _ in range(2):
        svc = MediaSurfServices(config=CFG, data_dir=str(tmp_path))
        assert svc.video_cache.discussion is svc.discussion and not hasattr(svc, "pipeline")
        await svc.shutdown()
        assert svc.video_cache._retired and svc.discussion.closed


async def test_real_long_gop_sparse_sampling(tmp_path):
    if not (native.media_tool("ffmpeg") and native.media_tool("ffprobe")):
        pytest.skip("ffmpeg unavailable")
    src = tmp_path / "long.mp4"
    native.run_media("ffmpeg", "-v", "error", "-f", "lavfi", "-i", "testsrc2=s=160x90:r=2:d=1850",
                     "-an", "-c:v", "libx264", "-threads", "1", "-preset", "ultrafast", "-g", "90", src)
    out = tmp_path / "board.jpg"
    samples = []
    result = await evidence.storyboard(src, out, sample_times=samples, peaks=[1400])
    assert result == out and min(samples) < 2 and max(samples) > 1845
    assert any(abs(t-1400) <= 4 for t in samples)


async def test_long_bili_normal_route_first(service, monkeypatch):
    obj = service.discussion.bilibili
    monkeypatch.setattr(bili, "_read_peaks", AsyncMock(return_value=[1920]))
    read = AsyncMock(return_value={"status":"ready"})
    monkeypatch.setattr(obj, "_read_visual", read)
    info = NS(duration=2000, title="片子", raw={"cid":2})
    transcript = AsyncMock(return_value=("对白", "platform_subtitle", []))
    result = await obj._read_media(transcript(), "BV1234567890", info, ROOM, event=event(),
                                   detail=False, strategy="always_visual", force_visual=False, frame_limit=None)
    read.assert_awaited_once()
    assert result["peaks"] == [1920]


async def test_public_js_stream_with_login_prompt(monkeypatch, tmp_path):
    page = '请先登录<input type="password"><script>player("https://example.org/v.mp4")</script>'
    download = AsyncMock(side_effect=[("https://example.org/", page), None])
    monkeypatch.setattr(generic_video, "download", download)
    monkeypatch.setattr(generic_video, "extract", Mock(return_value="https://example.org/v.mp4"))
    assert await generic_video.fetch("https://example.org/", tmp_path/"video", False)
    assert download.await_args.args[0] == "https://example.org/v.mp4"


async def test_overseas_caption_intervals_and_text_fallback():
    vtt = "WEBVTT\n\nid\n00:02.500 --> 00:03.750 align:start\n안녕\n\n01:00:03.000 --> 01:00:05.500\n안녕"
    rows = []
    assert overseas_video.parse_caption(vtt.encode(), "vtt", segments=rows) == "안녕"
    assert [(x["start"], x["end"]) for x in rows] == [(2.5, 3.75), (3603, 3605.5)]
    pipeline = NS(describe=AsyncMock(return_value={"text":"[00:02] 画面"}))
    data = await overseas_video.evidence("youtube", [("https://a.googlevideo.com/x.mp4", False)],
                                          pipeline, event(), audio=False, direct=False)
    assert pipeline.describe.await_args.kwargs["storyboard_path"] is None and data["text"]


@pytest.mark.parametrize("case", ["hit", "expired", "other", "guest", "withdrawn", "multiple", "interleaved", "gap", "late_recall"])
async def test_json_native_followup(service, monkeypatch, case):
    d = service.discussion
    card = event(extra=[type("Json", (), {})()])
    target = ("bilibili", "BV1234567890")
    import time
    now = time.monotonic()
    if case in {"multiple", "interleaved"}:
        d.recent.observe(card, target, cid="turn", now=now-10)
        if case == "interleaved":
            d.recent.observe(event("链接"), target, cid="turn", now=now-9)
        card.message_obj.message_id = "2"
    if case == "other":
        card.get_sender_id = lambda: "other"
    d.recent.observe(card, target, cid="turn", now=now-(21 if case == "expired" else 8))
    ev = event("精看", sender="guest" if case == "guest" else "owner")
    recall = dict(group_id="room", message_id="1")
    if case == "withdrawn":
        d.recent.withdraw(ev, recall)
    if case == "gap":
        d.recent.advance(event("插话"))
    await d.observe(ev)
    read = AsyncMock(return_value=dict(clip(1), bvid=target[1]))
    monkeypatch.setattr(d, "read_video", read)
    await d.inject(ev, NS(extra_user_content_parts=[]))
    if case in {"hit", "late_recall"}:
        assert read.await_args.args[0] == target[1]
        if case == "late_recall":
            d.recent.withdraw(ev, recall)
        assert native.requested(ev, CFG) == (case == "hit")
        assert d.recent.take(ev, cid="turn") is None
    else:
        read.assert_not_awaited()
        if case != "expired":
            assert not native.requested(ev, CFG)
        else:
            assert getattr(ev, "_native_card_target", None) is None


@pytest.mark.parametrize("mode", ["success", "subtitle", "audio", "untimed", "preview", "both_failed"])
async def test_paid_bili_tool_tracks(service, monkeypatch, mode):
    from astrbot_plugin_media_surf.media.core.types import VideoInfo
    bv = "BV1234567890"
    ev = event("精看")
    svc = service
    svc.config = replace(CFG, discussion_allow_audio_asr=True, enable_video_visual_understanding=True)
    svc.http_client = object()
    svc.record_media = Mock()
    svc.visual = visual.VideoVisualEvidence(svc)
    reader = svc.discussion.bilibili
    monkeypatch.setattr(registry, "resolve_bvid", AsyncMock(return_value=bv))
    monkeypatch.setattr(bili, "get_video_info", AsyncMock(return_value=VideoInfo(bv, "示例", duration=8, raw={"cid":1})))
    for name in ("get_hot_comments", "_read_danmaku", "_read_peaks"):
        monkeypatch.setattr(bili, name, AsyncMock(return_value=[]))
    subtitle = ("平台字幕", "platform_subtitle", [dict(start=0, end=5, text="平台字幕")])
    monkeypatch.setattr(reader, "_read_transcript", AsyncMock(return_value=subtitle if mode == "subtitle"
                                                               else ("", "metadata_only", [])))
    monkeypatch.setattr(visual, "find_ffmpeg", lambda: __file__)
    dash = {k:[dict(mimeType=k+"/mp4", height=360, bandwidth=50000, baseUrl="https://example.invalid/?secret")]
            for k in ("video", "audio")}
    monkeypatch.setattr(visual, "get_video_playback", AsyncMock(return_value={"data":{"timelength":8000, "dash":dash}}))
    async def fetch(urls, dest, bvid):
        if mode in {"preview", "both_failed"} or (dest.suffix == ".mp4") != (mode == "success"):
            raise visual.aiohttp.ClientResponseError(None, (), status=403, message="secret")
        dest.write_bytes(b"clip")
    monkeypatch.setattr(svc.visual, "_download", fetch)
    monkeypatch.setattr(svc.visual, "probe_local", AsyncMock(return_value=(8, True)))
    warning = Mock()
    monkeypatch.setattr(visual, "logger", Mock(warning=warning))
    monkeypatch.setattr(bili, "logger", Mock(warning=warning))
    preview = dict(status="ready", route="videoshot", visual_text="预览画面", text="预览画面")
    monkeypatch.setattr(reader, "_read_preview", AsyncMock(return_value=preview if mode == "preview" else None))
    api = Mock(return_value="[00:02] 原片细节")
    monkeypatch.setattr(native, "analyze", api)
    speech = "保留转写" if mode == "untimed" else "[00:00-00:05] 保留转写"
    monkeypatch.setattr(routes.VideoPipeline, "audio_evidence", AsyncMock(return_value=speech))
    remember = AsyncMock(wraps=svc.discussion.remember)
    monkeypatch.setattr(svc.discussion, "remember", remember)
    tool = registry._make_search_download_tool(svc)
    result = await tool.call(NS(context=NS(event=ev)), video=bv)
    assert remember.await_count, "tool did not remember evidence"
    record = remember.await_args.args[1]
    svc.record_media.assert_called_once()
    assert svc.record_media.call_args.args[:2] == ("video", "bilibili")
    logs = " ".join(call.args[0] % call.args[1:] for call in warning.call_args_list)
    assert "secret" not in logs and "HTTP_403" in logs
    if mode == "success":
        assert "track=audio" in logs and record["native_summary"] == api.return_value
        assert record["visual"]["ref"] in svc.video_cache.entries
        api.assert_called_once()
    elif mode in {"preview", "both_failed"}:
        assert "track=video" in logs and "track=audio" in logs
        assert record["basis"] == ("visual_only" if mode == "preview" else "metadata_only")
        if mode == "both_failed":
            assert "no subtitle" in logs
        api.assert_not_called()
    else:
        assert "track=video" in logs and record["visual"]["degradation"] == "audio_only"
        assert record["basis"] == ("platform_subtitle" if mode == "subtitle" else "video_asr")
        assert record["text"] == ("平台字幕" if mode == "subtitle" else "保留转写")
        api.assert_not_called()


async def test_card_unpack_recall_before_upload(service, monkeypatch, tmp_path):
    from astrbot_plugin_media_surf.media.parsing import card_unpacker
    d = service.discussion
    part = type("Json", (), {})()
    part.data = json.dumps({"meta":{"news":{"jumpUrl":"https://www.bilibili.com/video/BV1234567890"}}})
    card = event(extra=[part])
    await card_unpacker.materialize_event(card, CFG)
    await d.observe(card)
    ev = event("精看")
    await d.observe(ev)
    assert d.recent.native_target(ev, cid="turn") == ("bilibili", "BV1234567890")
    with pytest.raises(ValueError, match="native_card_target_mismatch"):
        await d.read_video("BV1234567890?p=2", event=ev)
    with pytest.raises(ValueError, match="native_card_target_mismatch"):
        await d.read_video("BV1234567891", event=ev)
    def transcode(path, *_args, **_kwargs):
        d.recent.withdraw(ev, dict(group_id="room", message_id="1"))
        return path
    monkeypatch.setattr(native, "prepare_video", transcode)
    monkeypatch.setattr(native, "credentials", lambda config: ("offline", None))
    client = MagicMock()
    monkeypatch.setattr(native.httpx, "Client", client)
    src = tmp_path/"test.mp4"
    src.write_bytes(b"clip")
    assert not await native.inspect(ev, CFG, src)
    client.assert_called_once()
    client.return_value.__enter__.return_value.post.assert_not_called()
    assert not native.requested(ev, CFG)


@pytest.mark.parametrize("seconds, allowed", [(20, True), (20.001, False)])
async def test_card_exact_window(service, seconds, allowed):
    recent = service.discussion.recent
    card = event(extra=[type("Json", (), {})()])
    recent.observe(card, ("bilibili", "BV1234567890"), now=0)
    ev = event("精看")
    recent.advance(ev)
    assert bool(recent.native_target(ev, now=seconds)) == allowed


@pytest.mark.parametrize("platform", ["douyin", "kuaishou"])
async def test_native_public_card_redirect(service, monkeypatch, platform):
    d = service.discussion
    card = event(extra=[type("Json", (), {})()])
    short = "https://example.invalid/short"
    d.recent.observe(card, (platform, short), cid="turn")
    ev = event("精看")
    await d.observe(ev)
    service.visual = visual.VideoVisualEvidence(service)
    service.config = replace(CFG, enable_video_visual_understanding=True)
    record = dict(platform=platform, url="https://example.invalid/canonical", douyin_video=True,
                  video_urls=["https://example.invalid/clip"], basis="metadata_only", text="示例")
    reader = discussion._PUBLIC[platform]
    monkeypatch.setattr(reader, "read", AsyncMock(return_value=record))
    async def fetch(url, path):
        path.write_bytes(b"clip")
    monkeypatch.setattr(reader, "fetch_video", fetch)
    monkeypatch.setattr(discussion, "find_ffmpeg", lambda: __file__)
    monkeypatch.setattr(discussion, "probe_local_video", AsyncMock(return_value=(8, True)))
    api = Mock(return_value="[00:02] 细节")
    monkeypatch.setattr(native, "analyze", api)
    await d.inject(ev, NS(extra_user_content_parts=[]))
    assert await native.recent(service, ev) == api.return_value
    api.assert_called_once()
