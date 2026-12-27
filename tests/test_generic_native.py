"""Offline contracts. No external requests or media processes."""
import json
from pathlib import Path
from threading import Event
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, MagicMock, Mock

import pytest

from astrbot_plugin_media_surf.main import MediaSurfPlugin
from astrbot_plugin_media_surf.media import generic_video as web, native_video as native, video_routes as routes
from astrbot_plugin_media_surf.media.core.config import PluginConfig
from astrbot_plugin_media_surf.media.core.llm_usage import record_usage

PAGE = "https://example.org/watch"
CLIP = "https://example.org/clip.mp4"
OWNER = "demo:FriendMessage:owner"
CFG = PluginConfig(owner_qq_umo=OWNER, enable_native_video_api=True, native_video_model="test-vision-model")


class Response:
    def __init__(self, data, mime="text/html", status=200, **headers):
        self.status, self.headers, self.content_type = status, headers, mime
        self.data = data.encode()
        self.content_length = len(self.data)
        self.content = self

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        pass

    async def iter_chunked(self, size):
        yield self.data

    def raise_for_status(self):
        pass


def serve(monkeypatch, *responses):
    get = Mock(side_effect=responses)
    monkeypatch.setattr(web, "anonymous_session", lambda: NS(get=get))
    monkeypatch.setattr(web, "extract", Mock(return_value=""))
    return get


@pytest.mark.asyncio
@pytest.mark.parametrize("html", [
    '<meta property="og:video" content="/clip.mp4">',
    '<meta property="og:video:url" content="clip.mp4">',
    '<meta property="og:video:secure_url" content="/clip.mp4">',
    '<meta name="twitter:player:stream" content="/clip.mp4">',
    '<video src="/clip.mp4"></video>', '<video><source src="clip.mp4"></video>',
])
async def test_direct(monkeypatch, tmp_path, html):
    get = serve(monkeypatch, Response(html), Response("movie", "video/mp4"))
    dest = tmp_path / "video"
    assert await web.fetch(PAGE, dest, False)
    assert dest.read_bytes() == b"movie" and str(get.call_args.args[0]) == CLIP
    assert not get.call_args.kwargs["allow_redirects"]
    web.extract.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize("html", ["新闻图文", "请先登录 <video>", "DRM <video>", "Sign in to view player"])
async def test_skip(monkeypatch, tmp_path, html):
    serve(monkeypatch, Response(html))
    assert not await web.fetch(PAGE, tmp_path / "v", False)
    web.extract.assert_not_called()


@pytest.mark.asyncio
async def test_offline_fallback(monkeypatch, tmp_path):
    serve(monkeypatch, Response("player"), Response("movie", "video/webm"))
    web.extract.return_value = CLIP
    assert await web.fetch(PAGE, tmp_path / "v", False)
    web.extract.assert_called_once_with(PAGE, "player")


def test_command(monkeypatch):
    run = Mock(return_value=NS(stdout=json.dumps(CLIP)))
    monkeypatch.setattr(web.subprocess, "run", run)
    assert web.extract(PAGE, "player") == CLIP
    args, kw = run.call_args.args[0], run.call_args.kwargs
    assert PAGE not in args and not kw["shell"] and kw["timeout"] == 20
    assert {"--no-playlist", "--max-filesize", "--socket-timeout", "--ignore-config", "--skip-download"} <= set(args)
    assert not any("cookie" in arg for arg in args)


@pytest.mark.asyncio
@pytest.mark.parametrize("dest", ["http://localhost/", "http://127.0.0.1/", "http://192.168.1.2/", "ftp://example.org/"])
async def test_redirect(monkeypatch, tmp_path, dest):
    get = serve(monkeypatch, Response("", status=302, Location=dest))
    with pytest.raises(ValueError):
        await web.fetch(PAGE, tmp_path / "v", False)
    assert get.call_count == 1


@pytest.mark.asyncio
async def test_nested_checks(monkeypatch, tmp_path):
    get = serve(monkeypatch, Response('<video src="http://localhost/movie.mp4">'))
    web.extract.return_value = "http://127.0.0.1/"
    with pytest.raises(ValueError):
        await web.fetch(PAGE, tmp_path / "v", False)
    assert get.call_count == 1
    serve(monkeypatch, Response("#EXTM3U\nmovie.ts\n#EXT-X-ENDLIST", "application/x-mpegurl"),
          Response("part", "video/mp2t"))
    assert await web.fetch(PAGE, tmp_path / "v", False)
    assert (tmp_path / "v").read_bytes() == b"part"


def event(text="精看", origin=OWNER, extras=(), sender="owner"):
    plain = type("Plain", (), {"text": text})()
    ev = NS(unified_msg_origin=origin, message_str=text, is_private_chat=lambda: "FriendMessage" in origin,
            get_sender_id=lambda: sender, get_group_id=lambda: "room" if "GroupMessage" in origin else "", get_messages=lambda: [plain, *extras], _media_surf_turn_cid="turn")
    native.capture(ev, CFG)
    return ev


@pytest.mark.asyncio
@pytest.mark.parametrize("res", [Response("", status=403), Response("x"*1500001), TimeoutError()])
async def test_silent(monkeypatch, res):
    serve(monkeypatch, res)
    assert not await web.read(NS(config=CFG), event("看看"), PAGE)


def test_config():
    assert PluginConfig().enable_generic_web_video
    for raw in ({}, {"enable_native_video_api": True}, {"discussion": {"enable_native_video_api": "true"}}):
        assert not PluginConfig.from_mapping(raw).enable_native_video_api
    cfg = PluginConfig.from_mapping({"discussion": {"enable_native_video_api": True, "native_video_max_sec": 900}})
    assert cfg.enable_native_video_api and cfg.native_video_max_sec == 900


@pytest.mark.parametrize("text", ["精看", "逐秒看", "原生视频看", "用视频API看", "用api看视频", "请精看 " + PAGE])
def test_explicit(text):
    assert native.requested(event(text), CFG)


@pytest.mark.asyncio
async def test_no_inferred_permission(monkeypatch, tmp_path):
    api = Mock()
    monkeypatch.setattr(native, "analyze", api)
    svc = NS(config=CFG)
    for ev in [None, event("不要精看"), event("精看视频怎么收费？"), event("精看 " + PAGE + "，取消"), event("精看一下，先别上传"),
               event("看看视频"), event("精看", "demo:FriendMessage:guest"), event("精看", "demo:GroupMessage:owner", sender="guest"),
               event("不用精看"), event("精看 " + PAGE + " 多少钱")]:
        assert not native.requested(ev, CFG)
        assert "仅限" in await native.recent(svc, ev, "精看")
    path = tmp_path / "clip.mp4"
    path.write_bytes(b"movie")
    pipe = routes.VideoPipeline(NS(), config=CFG)
    monkeypatch.setattr(routes, "find_ffmpeg", lambda: None)
    await pipe.describe(path, event=event(), surf=True, native_current=True, allow_audio=False, allow_visual=False)
    api.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize("origin", [OWNER, "demo:GroupMessage:room"])
async def test_tool_and_one_charge(monkeypatch, tmp_path, origin):
    src = tmp_path / "clip.mp4"
    src.write_bytes(b"video")
    api = Mock(return_value="细节")
    monkeypatch.setattr(native, "analyze", api)
    cache = NS(resolve=Mock(return_value=NS(path=src)))
    plugin = NS(_services=NS(config=CFG, video_cache=cache, astrbot_context=NS()))
    tool = MediaSurfPlugin.video_native_inspect.__wrapped__
    ev = event("用视频API看", origin)
    assert native.requested(ev, CFG)
    assert await tool(plugin, ev, "开场") == "细节"
    assert await tool(plugin, ev, "开场") == "细节"
    assert not api.call_args.args[0].exists()
    assert "仅限" in await tool(plugin, event("别精看"), "精看")
    assert "未取得" in await tool(plugin, event("精看 " + PAGE))
    api.assert_called_once()
    cache.resolve.assert_called_once_with(origin + "\nturn" + ("" if origin == OWNER else "\nowner"), "")


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", [TimeoutError(), native.TooLong(), RuntimeError(), None])
async def test_free_fallback(monkeypatch, tmp_path, failure):
    cfg = CFG if failure else PluginConfig(owner_qq_umo=OWNER)
    src = tmp_path / "clip.mp4"
    src.write_bytes(b"movie")
    api = Mock(side_effect=failure)
    monkeypatch.setattr(native, "analyze", api)
    monkeypatch.setattr(routes, "find_ffmpeg", lambda: "mock")
    cache = routes.VideoCache()
    pipe = routes.VideoPipeline(NS(), config=cfg, cache=cache)
    monkeypatch.setattr(pipe, "_analyze", AsyncMock(return_value={"text": "画面", "transcript": "声音"}))
    ev = event()
    try:
        result = await pipe.describe(src, event=ev, native_current=True, source_probe=(3, True))
        assert result["text"] == "画面" and result["transcript"] == "声音" and result["ref"]
        assert "回退" in ev._native_notice and api.call_count == int(bool(failure))
    finally:
        cache.close()


@pytest.mark.parametrize("case", ["ok", "error", "incomplete", "delete_error"])
def test_cleanup_and_usage(monkeypatch, tmp_path, case):
    src = tmp_path / "movie.webm"
    src.write_bytes(b"movie")
    monkeypatch.setattr(native, "credentials", lambda _: ("", None))
    monkeypatch.setattr(native, "probe", lambda _: ({"duration": "180"}, {"height": 1080}, {}))
    files = []
    def transcode(*args):
        assert "720" in args[args.index("-vf")+1] and args[args.index("-protocol_whitelist")+1] == "file"
        files.append(Path(args[-1]))
        files[-1].write_bytes(b"movie")
    monkeypatch.setattr(native, "run_media", transcode)
    monkeypatch.setattr(native, "record_usage", lambda *a, **k: record_usage(*a, directory=tmp_path, **k))
    client = MagicMock()
    monkeypatch.setattr(native.httpx, "Client", lambda **kw: NSClient(client))
    def response(data):
        return NS(raise_for_status=lambda: NS(json=lambda: data))
    result = {"status": "completed", "usage": {"input_tokens": 5, "output_tokens": 3,
              "output_tokens_details": {"reasoning_tokens": 1}}, "output": [
              {"type": "video_read_call"}, {"type": "message", "content": [{"type": "output_text", "text": "完成"}]}]}
    if case == "incomplete":
        result["output"] = []
    client.post.side_effect = [response({"id": "sample"}), TimeoutError() if case == "error" else response(result)]
    client.delete.return_value = response({"deleted": case != "delete_error"})
    if case in ("ok", "delete_error"):
        assert native.analyze(src, "精看", CFG, Event()) == "完成"
    else:
        with pytest.raises((TimeoutError, ValueError)):
            native.analyze(src, "精看", CFG, Event())
    client.delete.assert_called_once_with(native.BASE + "/files/sample", timeout=10)
    assert not files[0].exists() and not files[0].parent.exists()
    body = client.post.call_args.kwargs["json"]
    assert body["tools"][0]["type"] == "video_read" and "max_output_tokens" not in body and not body["store"]
    row = json.loads((tmp_path / "usage_log.jsonl").read_text("utf8"))
    assert row["purpose"] == "NATIVE_VIDEO_API" and row["model"] == CFG.native_video_model
    if case != "error":
        assert (row["in"], row["out"], row["reasoning_tokens"]) == (5, 3, 1)


class NSClient:
    def __init__(self, client):
        self.client = client

    def __enter__(self):
        return self.client

    def __exit__(self, *args):
        pass


def test_limits(monkeypatch, tmp_path):
    src = tmp_path / "movie.webm"
    src.write_bytes(b"movie")
    monkeypatch.setattr(native, "probe", lambda _: ({"duration": 181}, {}, {}))
    with pytest.raises(native.TooLong):
        native.prepare_video(src, tmp_path, max_sec=180)
    monkeypatch.setattr(native, "probe", lambda _: ({"duration": 10}, {}, {}))
    def oversize(*args):
        with Path(args[-1]).open("wb") as f:
            f.truncate(512_000_001)
    monkeypatch.setattr(native, "run_media", oversize)
    with pytest.raises(RuntimeError):
        native.prepare_video(src, tmp_path)
    assert list(tmp_path.iterdir()) == [src]


@pytest.mark.asyncio
async def test_owner_message_direct_and_cache(monkeypatch, tmp_path):
    cache = routes.VideoCache()
    service = NS(config=CFG, video_cache=cache, astrbot_context=NS())
    plugin = NS(_services=service, _inject_media=AsyncMock())
    plugin._inject_native = MediaSurfPlugin._inject_native.__get__(plugin)
    src = tmp_path / "clip.mp4"
    src.write_bytes(b"movie")
    api = Mock(return_value="时间点证据")
    monkeypatch.setattr(native, "analyze", api)
    ev = event("精看 " + PAGE)
    req = NS(extra_user_content_parts=[])
    try:
        pipe = routes.VideoPipeline(NS(), config=CFG, cache=cache)
        assert (await pipe.describe(src, event=ev, native_current=True))["route"] == "native_inspect"
        await MediaSurfPlugin.inject_video_discussion.__wrapped__(plugin, ev, req)
        assert "时间点证据" in req.extra_user_content_parts[0].text
        assert cache.resolve(OWNER + "\nturn").path.read_bytes() == b"movie"
        assert not cache.resolve(OWNER + "\nother")
        api.assert_called_once()
    finally:
        cache.close()


@pytest.mark.asyncio
async def test_dispatch_priority(tmp_path, monkeypatch):
    from dataclasses import replace
    from astrbot_plugin_media_surf.media import discussion, overseas_router
    services = NS(config=CFG, data_dir=tmp_path, astrbot_context=NS())
    handler = discussion.VideoDiscussion(services)
    handler.scope_for_event = AsyncMock(return_value="scope")
    monkeypatch.setattr(web, "read", AsyncMock(return_value="常规音画"))
    monkeypatch.setattr(overseas_router, "read_overseas", AsyncMock(return_value="专用解析"))
    request = NS(extra_user_content_parts=[])
    await handler.inject(event(PAGE), request)
    assert "常规音画" in request.extra_user_content_parts[0].text
    web.read.assert_awaited_once()
    web.read.reset_mock()
    link = "https://www.youtube.com/watch?v=abcdefghijk"
    await handler.inject(event(link), request)
    overseas_router.read_overseas.assert_not_awaited()
    await handler.inject(event("精看 " + link), request)
    overseas_router.read_overseas.assert_awaited_once()
    services.config = replace(CFG, enable_generic_web_video=False)
    await handler.inject(event(PAGE), request)
    web.read.assert_not_awaited()
    await handler.close()


@pytest.mark.asyncio
async def test_forward_single_use(monkeypatch):
    from astrbot_plugin_media_surf.media import companion_bridge
    cache = routes.VideoCache()
    svc = NS(config=CFG, astrbot_context=NS(), video_cache=cache)
    api = Mock(return_value="已精看")
    monkeypatch.setattr(native, "analyze", api)
    ev = event("精看", extras=[type("Forward", (), {})()])
    try:
        await companion_bridge._read_forward_video(svc, ev, CLIP, AsyncMock(return_value=b"movie"))
        assert ev._native_answer == "已精看"
        api.assert_called_once()
    finally:
        cache.close()


@pytest.mark.asyncio
async def test_no_private_dns(monkeypatch):
    from astrbot_plugin_media_surf.media import public_http
    monkeypatch.setattr(public_http.aiohttp.resolver.ThreadedResolver, "resolve",
                        AsyncMock(return_value=[{"host": "192.168.1.3"}]))
    with pytest.raises(OSError):
        await public_http.PublicResolver().resolve("example.org", 443)


def test_source_priority(monkeypatch):
    monkeypatch.setattr(native, "get_astrbot_data_path", lambda: ".")
    monkeypatch.setattr(Path, "read_text", lambda *a, **kw: json.dumps({"provider_sources": [
        {"id": "openai", "api_base": native.BASE, "key": ["second"]},
        {"id": "openai-responses", "api_base": native.BASE, "key": ["first"]}]}))
    assert native.credentials(CFG)[0] == "first"
    monkeypatch.setenv("DEMO_NAME", "optional")
    assert native.credentials(PluginConfig(native_video_key_env="DEMO_NAME"))[0] == "optional"


@pytest.mark.asyncio
@pytest.mark.parametrize("origin,sender,text", [
    ("demo:GroupMessage:owner", "guest", "精看"),
    ("demo:GroupMessage:room", "guest", "用视频API看"),
    ("demo:GroupMessage:room", "owner", "别精看"),
    ("demo:GroupMessage:room", "", "精看"),
    ("other:GroupMessage:room", "owner", "精看"),
    (OWNER, "guest", "精看"),
])
async def test_native_sender_guard(origin, sender, text):
    ev = event(text, origin, sender=sender)
    assert not native.requested(ev, CFG)
    tool = MediaSurfPlugin.video_native_inspect.__wrapped__
    assert "仅限" in await tool(NS(_services=NS(config=CFG)), ev, "精看")
