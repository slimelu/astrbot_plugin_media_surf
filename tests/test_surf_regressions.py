"""Offline checks for scheduling, delivery, media preparation and workbench behavior."""

import asyncio
import json
import shutil
import sqlite3
import subprocess
import threading
import time
from contextlib import closing
from dataclasses import replace
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, MagicMock, Mock

import pytest
from astrbot.core import session_overrides
from astrbot_plugin_media_surf import webui
from astrbot_plugin_media_surf.media import daily_brief_web as brief
from astrbot_plugin_media_surf.media import native_video as n
from astrbot_plugin_media_surf.media import video_routes, visual
from astrbot_plugin_media_surf.media.bili_surf import service
from astrbot_plugin_media_surf.media.core import config
from astrbot_plugin_media_surf.media.core import host_bridge as hb
from astrbot_plugin_media_surf.media.core import share_gate as gate
from astrbot_plugin_media_surf.media.tieba_dive import jobs, store, tieba

ROOT = Path(__file__).resolve().parents[1]
OWNER = "demo:FriendMessage:owner"
CFG = config.PluginConfig(owner_qq_umo=OWNER, enable_native_video_api=True, native_video_daily_limit=1)
BV = "BV1234567890"


@pytest.fixture
def surf(tmp_path):
    cookies = {field: "fixture" for field in service.AUTH_FIELDS}
    services = NS(
        config=CFG,
        data_dir=tmp_path,
        cookies=NS(get=lambda: cookies),
        update_cookies=Mock(),
        prepare_account_cookies=AsyncMock(return_value=cookies),
        bili_guest=NS(),
    )
    worker = service.BiliSurf(NS(_services=services, context=None, _raw_config={}))
    worker.settings["enabled"] = True
    worker._quiet = AsyncMock(return_value=False)
    yield worker
    worker.db.close()


@pytest.mark.parametrize(
    "query,expected", [("?x=1#part", 7), ("?p=1", 1), ("?p=5", 5), ("?p=bad", None), ("?p=4&p=1", None)]
)
async def test_watchlist_short_link_page(surf, query, expected):
    result = MagicMock()
    result.__aenter__.return_value.headers = {"Location": "https://www.bilibili.com/video/" + BV + query}
    surf.api.session = NS(get=Mock(return_value=result))
    link = "https://b23.tv/Abc?p=7&tracking=omit"
    if expected:
        assert (await surf.add_watchlist(link))["page"] == expected
        assert surf.db.jobs("watchlist")[0]["payload"]["page"] == expected
    else:
        with pytest.raises(ValueError):
            await surf.add_watchlist(link)
        assert not surf.db.jobs("watchlist")
    surf.api.session.get.assert_called_once_with("https://b23.tv/Abc", allow_redirects=False)
    with pytest.raises(ValueError):
        await surf.add_watchlist("https://b23.tv/Abc?p=-1")


async def test_like_offline_then_success(tmp_path):
    with store.Store(tmp_path, {}) as db:
        client = object.__new__(tieba.TiebaClient)
        client.roam_read_only = None
        client._write_fid = AsyncMock(return_value="17")
        client.tbs = AsyncMock(side_effect=[TimeoutError(), "", "test", "test"])
        client._form = AsyncMock(return_value={"error_code": 0})
        worker = NS(
            write=asyncio.Lock(),
            permits=lambda *_: True,
            writable=lambda: True,
            account=object(),
            can_like=lambda _: True,
            client=client,
            store=db,
            _renew_lease=AsyncMock(return_value=True),
        )
        for expected in (0, 0, 1, 1):
            await jobs.Dive.maybe_like(worker, "42", {"spid": "99", "bar": "测试"}, manual=True)
            assert db.count("like", time.time()) == expected
            with db.database() as conn:
                assert conn.execute("SELECT count(*) FROM seen WHERE kind='like'").fetchone()[0] == expected
        assert client._form.await_count == 1
        assert client._form.await_args.kwargs["tbs"] == "test"
        assert client._form.await_args.kwargs["obj_type"] == "2"


def event():
    return NS(
        _native_instruction="精看",
        get_sender_id=lambda: "owner",
        is_private_chat=lambda: True,
        get_group_id=lambda: "",
        unified_msg_origin=OWNER,
        get_messages=lambda: [],
        get_extra=lambda k, d=None: d,
    )


@pytest.fixture
def clip(tmp_path):
    if not (shutil.which("ffmpeg") and shutil.which("ffprobe")):
        pytest.skip("ffmpeg and ffprobe required")
    movie, sound = tmp_path / "test.mp4", tmp_path / "test.m4a"
    n.run_media(
        "ffmpeg",
        "-v",
        "error",
        "-f",
        "lavfi",
        "-i",
        "color=s=96x64:d=1.5",
        "-f",
        "lavfi",
        "-i",
        "sine=frequency=880:duration=1.5",
        "-map",
        "0:v",
        "-c:v",
        "libx264",
        movie,
        "-map",
        "1:a",
        "-c:a",
        "aac",
        sound,
    )
    return movie, sound


@pytest.mark.parametrize("large", [True, False])
async def test_failed_cdn_and_audible_upload(clip, tmp_path, monkeypatch, large):
    movie, sound = clip
    reader = visual.VideoVisualEvidence(NS(data_dir=tmp_path, http_client=None))
    dash = dict(
        video=[dict(mimeType="video/mp4", height=64, bandwidth=100, baseUrl="slow", backupUrl=["ok"])],
        audio=[dict(mimeType="audio/mp4", bandwidth=100, baseUrl="audio")],
    )
    monkeypatch.setattr(
        visual, "get_video_playback", AsyncMock(return_value={"data": dict(dash=dash, timelength=1500)})
    )
    monkeypatch.setattr(visual, "find_ffmpeg", lambda: str(n.media_tool("ffmpeg")))
    monkeypatch.setattr(visual, "DOWNLOAD_TIMEOUT", 1)
    monkeypatch.setattr(visual, "MAX_BYTES", 128 * 1024)
    merge = AsyncMock(side_effect=OSError())
    monkeypatch.setattr(visual, "run_ffmpeg", merge)

    async def download(urls, target, bvid):
        if urls == ["slow"]:
            target.write_bytes(b"partial")
            raise TimeoutError("individual CDN read timeout")
        assert not target.exists()
        shutil.copyfile(sound if urls == ["audio"] else movie, target)
        if large and urls == ["ok"]:
            with target.open("ab") as stream:
                stream.truncate(visual.MAX_BYTES - 1)

    reader._download = download
    reader.probe_local = AsyncMock(return_value=(1.5, True))
    monkeypatch.setattr(n, "credentials", lambda _: ("fixture", None))
    monkeypatch.setattr(n, "record_usage", Mock())
    client = MagicMock()
    client.__enter__.return_value = client
    monkeypatch.setattr(n.httpx, "Client", lambda **kw: client)
    uploaded = tmp_path / "actual.mp4"

    def post(url, **kw):
        if url.endswith("/files"):
            uploaded.write_bytes(kw["files"]["file"][1].read())
            with closing(sqlite3.connect(next(tmp_path.rglob("native_quota.sqlite3")))) as conn:
                assert conn.execute("SELECT used FROM quota").fetchone()[0] == 1
            data = {"id": "demo"}
        else:
            data = {
                "status": "completed",
                "output": [
                    {"type": "video_read_call"},
                    {"type": "message", "content": [{"type": "output_text", "text": "ok"}]},
                ],
            }
        return NS(raise_for_status=lambda: NS(json=lambda: data))

    client.post.side_effect = post
    client.delete.return_value.raise_for_status.return_value.json.return_value = {"deleted": True}
    async with reader._playback(BV, "1", 1.5, True, True, False) as (path, probe, track):
        assert path and track and merge.await_count == int(not large)
        pipeline = video_routes.VideoPipeline(None, config=CFG)
        outcome = await pipeline.describe(
            path, event=event(), native_current=True, separate_audio=track, source_probe=probe, remember=False
        )
        assert outcome["route"] == "native_inspect"
        again = event()
        assert not await n.inspect(again, CFG, path, audio_path=track[0])
        assert "配额" in again._native_notice and client.post.call_count == 2
    assert n.probe(uploaded)[2]["codec_name"] == "aac"
    pcm = n.run_media("ffmpeg", "-v", "error", "-i", uploaded, "-map", "0:a", "-f", "s16le", "-")
    assert max(memoryview(pcm).cast("h")) > 1000


@pytest.mark.parametrize("fault", ["ffmpeg", "ffprobe", "duration", "credentials", "parameters", "bad_audio"])
async def test_no_quota_on_preflight(clip, tmp_path, monkeypatch, fault):
    movie, sound = clip
    cfg = CFG
    lookup = n.media_tool
    monkeypatch.setattr(n, "media_tool", lambda name: None if name == fault else lookup(name))
    monkeypatch.setattr(n, "credentials", Mock(side_effect=LookupError))
    if fault == "duration":
        cfg = replace(CFG, native_video_max_sec=1)
    if fault == "parameters":
        cfg = replace(CFG, native_video_model=" ")
    if fault == "bad_audio":
        sound.write_bytes(b"invalid audio")
    ev = event()
    assert not await n.inspect(ev, cfg, movie, audio_path=sound)
    if fault.startswith("ff"):
        assert "未找到 " + fault in ev._native_notice and "提供商" not in ev._native_notice
    if fault == "duration":
        assert "时长" in ev._native_notice
    if fault == "credentials":
        n.credentials.assert_called_once()
    assert not list(tmp_path.rglob("native_quota.sqlite3"))


@pytest.mark.parametrize(
    "hour,available,silent,minutes,permitted",
    [
        (5, False, False, 85, False),
        (5, True, False, 85, True),
        (10, True, True, 85, False),
        (10, True, False, 54, False),
        (10, True, False, 55, True),
    ],
)
async def test_sleep_union(tmp_path, monkeypatch, hour, available, silent, minutes, permitted):
    now = datetime(2026, 12, 19, hour, 40).timestamp()
    share = gate.ShareGate(None, tmp_path, lambda: (OWNER, ""), clock=lambda: now)
    share._route_history = AsyncMock(return_value=(OWNER, now - minutes * 60, []))
    state = (
        dict(available=True, silent=silent, busy=False, idle_ready=True)
        if available
        else dict(available=False, installed=False)
    )
    monkeypatch.setattr(gate, "companion_state", AsyncMock(return_value=state))
    assert bool(await share.preview("bili")) is permitted


async def test_persona_binding_and_send_interval(monkeypatch):
    bound = {}
    monkeypatch.setattr(session_overrides, "get_overrides", AsyncMock(return_value=bound))
    selected = dict(persona_id="role", prompt="私聊人设", bot_id="bot", account_id="account", resolved=True)
    guard = AsyncMock(return_value=selected)
    runtime = NS(controller=NS(native_extensions=NS(persona_guard=guard)))
    ctx = NS(scope=NS(bot_id="bot", account_id="account"), role_binding=NS(role=NS(subject_id="role")))
    monkeypatch.setattr(hb, "mobile_target_context", AsyncMock(return_value=(NS(runtime=runtime), None, ctx)))
    manager = NS(resolve_selected_persona=AsyncMock(return_value=("host", {"prompt": "宿主人设"}, False)))
    context = NS(persona_manager=manager)
    assert "私聊人设" in await config.with_private_persona(context, "test", OWNER)
    for key in ("agent.config.persona.persona_id", "agent.config.persona_id"):
        bound[key] = "host"
        assert "宿主人设" in await config.with_private_persona(context, "test", OWNER)
        bound.clear()
    assert "私聊人设" not in await config.with_private_persona(context, "test", "demo:GroupMessage:group")
    assert guard.await_count == 1
    selected["account_id"] = "wrong"
    assert "私聊人设" not in await config.with_private_persona(context, "test", OWNER)
    send = AsyncMock(return_value=True)
    monkeypatch.setattr(hb, "private_api", AsyncMock(return_value=NS(send_reality_touch_chat=send)))
    monkeypatch.setattr(hb.asyncio, "sleep", AsyncMock())
    assert await hb.send_share_two_part(context, OWNER, "hello", "https://example.org/", "test", Mock())
    assert send.await_count == 2
    hb.asyncio.sleep.assert_awaited_once_with(1.2)


@pytest.mark.parametrize("cancel", [True, False])
async def test_sqlite_locked_claim(surf, cancel):
    db = surf.db
    db.enqueue("job", "round", {}, 1)
    db.reset_running()
    surf._round = AsyncMock(return_value="ok")
    job = db.due(2)[0]
    with closing(sqlite3.connect(db.data_dir / "bili_surf.sqlite3")) as writer:
        writer.execute("BEGIN IMMEDIATE")
        task = asyncio.create_task(surf._run_job(job))
        started = time.monotonic()
        await asyncio.sleep(0.1)
        responsive = time.monotonic() - started < 1 and not task.done()
        if cancel:
            task.cancel()
        writer.rollback()
    if cancel:
        with pytest.raises(asyncio.CancelledError):
            await task
    else:
        await task
    assert responsive and db.jobs("round")[0]["status"] == ("pending" if cancel else "done")


async def test_renew_backoff(surf, monkeypatch):
    now = [1000000]
    monkeypatch.setattr(service, "time", NS(time=lambda: now[0]))
    query = AsyncMock(side_effect=[TimeoutError(), TimeoutError(), None])
    surf._renew.protocol.needs_refresh = query
    for delta, calls in [(0, 1), (899, 1), (1, 2), (1799, 2), (1, 3)]:
        now[0] += delta
        await surf.refresh_credentials(scheduled=True)
        assert query.await_count == calls
    assert surf.db.get("credential_check")["failures"] == 0


@pytest.mark.parametrize(
    "method,suffix,proxy,attempts",
    [
        ("GET", "info", "http://localhost:1234", 2),
        ("POST", "refresh", "http://localhost:1234", 1),
        ("GET", "info", "", 1),
        ("GET", "info", "bad", 1),
        ("GET", "other", "http://localhost:1234", 1),
    ],
)
async def test_proxy_only_safe_query(surf, method, suffix, proxy, attempts):
    surf.services.config = replace(CFG, fallback_proxy=proxy)
    request = Mock(side_effect=TimeoutError())
    surf.api.session = NS(request=request)
    with pytest.raises(TimeoutError):
        await surf.api.request(method, "https://passport.bilibili.com/x/passport-login/web/cookie/" + suffix)
    assert request.call_count == attempts
    assert "proxy" not in request.call_args_list[0].kwargs
    if attempts == 2:
        assert request.call_args.kwargs["proxy"] == proxy


@pytest.mark.parametrize("enabled,ready", [(True, True), (True, False), (False, False)])
async def test_doctor(monkeypatch, enabled, ready):
    cfg = replace(CFG, enable_native_video_api=enabled, native_video_model="fixture-model")
    monkeypatch.setattr(n, "media_tool", lambda name: name)
    monkeypatch.setattr(
        n,
        "credentials",
        Mock(return_value=("fixture-secret", None), side_effect=None if ready else LookupError),
    )
    monkeypatch.setattr(brief, "fallback_proxy", lambda _: None)
    monkeypatch.setattr(webui, "_ok", lambda obj, **kw: obj)
    monkeypatch.setattr(video_routes, "storyboard_provider", lambda *a, **kw: None)
    ui = NS(
        services=NS(config=cfg),
        plugin=NS(context=None, browser_qr=NS(status=lambda: dict(desktop_available=False, logged_in=False))),
        surf=None,
        tieba_dive=None,
        _xhs_status=AsyncMock(return_value={"logged_in": False, "source": "", "desktop_available": False}),
    )
    checks = {item["key"]: item for item in (await webui.WebUI.media_doctor(ui))["checks"]}
    assert checks["ffprobe"]["status"] == "ok"
    item = checks["native_video"]
    assert item["status"] == (("ok" if ready else "warn") if enabled else "info")
    assert ("已启用" if enabled else "未启用") in item["detail"]
    assert ("凭据已就绪" if ready else "凭据未就绪") in item["detail"]
    assert "fixture-model" in item["detail"] and "fixture-secret" not in str(checks)


def test_health_redaction():
    samples = [
        ("weibo", "ClientConnectorDNSError", 0, "DNS失败"),
        ("zhihu", "ConnectTimeout", 0, "连接超时"),
        ("rss:demo", "private payload", 503, "HTTP 5xx"),
        ("douyin", "empty_word_list", 200, "抓取为空"),
        ("untrusted", "https://example.org/?auth=private", 0, "请求失败"),
    ]
    raw = [dict(source=name, error=err, http_status=code, status="error") for name, err, code, _ in samples]
    for rows in (raw, brief._health_snapshot([(1, json.dumps(raw))])):
        result = webui._health(rows, ())
        assert len(result) == len(samples)
        assert [item["error"] for item in result] == [s[-1] for s in samples]
        assert "private" not in str(result)


def test_workbench_poll_and_render():
    folder = ROOT / "views/media_surf"
    css = (folder / "styles.css").read_text("utf8")
    js = (folder / "app.js").read_text("utf8")
    assert "skShimmer" not in css and ".sk-thumb," not in css and ".dy-watch:is(.is-open," in css
    assert js.count('$("btnCleanTemp").addEventListener') == 1 and "data-ui-clean-trigger" not in js
    assert "is-expanded" not in js and "state.dirty || state.rssDirty" in js
    assert "renderOverviewStage()" not in js.split("async function loadActiveStage()")[1].split("else if")[0]
    handler = js.split('$("mediaFilter").addEventListener')[1].split('$("btnClearAllCache")')[0]
    assert "renderFeeds();" in handler and "renderMediaStage();" not in handler
    fn = js[js.index("  function refreshRunningPoll()") : js.index("  function showLoadError")]
    code = (
        fn
        + """
let run, calls = 0, polling = false, state = {overview:{surf:{running:true}}}, document={hidden:true};
function getTiebaData(){return {}} function clearTimeout(){}
function setTimeout(fn,ms){if(ms!==4000)throw Error(); run=fn;}
async function loadOverview(){calls++}
(async()=>{refreshRunningPoll(); await run();if(calls)throw Error();
document.hidden=false;await run();if(calls!==1)throw Error()})()
"""
    )
    node = shutil.which("node")
    if not node:
        pytest.skip("Node.js unavailable")
    subprocess.run(
        [node, "-e", code], check=True, timeout=8, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0)
    )


async def test_cancellation_while_marking_done(surf):
    db = surf.db
    db.enqueue("final", "round", {}, 1)
    surf._round = AsyncMock(return_value="ok")
    mark = db.mark
    started = asyncio.Event()
    release = threading.Event()
    loop = asyncio.get_running_loop()

    def delayed(*args, **kwargs):
        loop.call_soon_threadsafe(started.set)
        assert release.wait(2)
        mark(*args, **kwargs)

    db.mark = delayed
    task = asyncio.create_task(surf._run_job(db.due(2)[0]))
    await asyncio.wait_for(started.wait(), 2)
    task.cancel()
    release.set()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert db.jobs("round")[0]["status"] == "done"


@pytest.mark.parametrize("cancel,changed", [(False, True), (True, True), (True, False)])
async def test_claim_refresh(surf, cancel, changed):
    db = surf.db
    db.reset_running()
    db.set("last_round_at", 123)
    db.enqueue("plan:old", "round", {}, 1)
    job = db.due(2)[0]
    real_claim = db.claim
    surf._round = AsyncMock(return_value="ok")
    started, release = asyncio.Event(), threading.Event()
    loop = asyncio.get_running_loop()

    def claim(key):
        result = real_claim(key)
        loop.call_soon_threadsafe(started.set)
        assert release.wait(4)
        return result

    db.claim = claim
    task = asyncio.create_task(surf._run_job(job))
    try:
        await asyncio.wait_for(started.wait(), 3)
        if changed:
            await surf.apply_settings(dict(surf.settings, enabled=False, schedule_mode="manual"))
        if cancel:
            task.cancel()
    finally:
        release.set()
    if cancel:
        with pytest.raises(asyncio.CancelledError):
            await task
    else:
        await task
    assert db.jobs("round")[0]["status"] == ("skipped" if changed else "pending")
    assert db.get("last_round_at") == 123 and not surf._running
    surf._round.assert_not_awaited()


async def test_manual_switch_during_due_query(surf, monkeypatch):
    surf.settings.update(schedule_mode="companion", verify_enabled=False)
    state = dict(available=True, silent=False, idle_ready=True)
    monkeypatch.setattr(service, "companion_state", AsyncMock(return_value=state))
    surf._maintenance = AsyncMock()
    surf._round = AsyncMock(return_value="ok")
    due = surf.db.due
    started, release = asyncio.Event(), threading.Event()
    loop = asyncio.get_running_loop()

    def delayed(*args, **kwargs):
        rows = due(*args, **kwargs)
        loop.call_soon_threadsafe(started.set)
        assert release.wait(4)
        return rows

    surf.db.due = delayed
    task = asyncio.create_task(surf._tick())
    try:
        await asyncio.wait_for(started.wait(), 3)
        await surf.apply_settings(dict(surf.settings, schedule_mode="manual", manual_times=""))
    finally:
        release.set()
    await task
    if surf._job_task:
        await surf._job_task
    surf._round.assert_not_awaited()
    assert not surf.db.jobs("round")


async def test_cancel_during_round_timestamp_write(surf):
    db = surf.db
    db.enqueue("plan:due", "round", {}, 1)
    surf._round = AsyncMock(return_value="ok")
    write = db.set
    started, release = asyncio.Event(), threading.Event()
    loop = asyncio.get_running_loop()

    def delayed(key, value):
        if key == "last_round_at":
            loop.call_soon_threadsafe(started.set)
            assert release.wait(4)
        write(key, value)

    db.set = delayed
    now = time.time()
    task = asyncio.create_task(surf._run_job(db.due(2)[0]))
    try:
        await asyncio.wait_for(started.wait(), 3)
        task.cancel()
    finally:
        release.set()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert db.jobs("round")[0]["status"] == "done"
    assert now <= db.get("last_plan_started", 0) <= db.get("last_round_at")


async def test_round_started(surf):
    surf.db.enqueue("plan:due", "round", {}, 1)
    surf._round = AsyncMock(return_value="ok")
    now = time.time()
    await surf._run_job(surf.db.due(2)[0])
    surf._round.assert_awaited_once()
    assert now <= surf.db.get("last_plan_started") <= surf.db.get("last_round_at")


async def test_first_source_can_use_whole_track_budget(tmp_path, monkeypatch):
    reader = visual.VideoVisualEvidence(NS(data_dir=tmp_path, http_client=None))
    dash = dict(
        video=[dict(mimeType="video/mp4", height=64, bandwidth=100, baseUrl="first", backupUrl=["b", "c"])]
    )
    monkeypatch.setattr(
        visual, "get_video_playback", AsyncMock(return_value={"data": dict(dash=dash, timelength=1500)})
    )
    monkeypatch.setattr(visual, "find_ffmpeg", lambda: __file__)
    monkeypatch.setattr(visual, "DOWNLOAD_TIMEOUT", 1)

    async def download(urls, target, bvid):
        if urls != ["first"]:
            raise OSError("backup down")
        await asyncio.sleep(0.55)
        target.write_bytes(b"ok")

    reader._download = download
    reader.probe_local = AsyncMock(return_value=(1.5, False))
    async with reader._playback(BV, "1", 1.5, True, False, False) as (path, probe, track):
        assert path and path.read_bytes() == b"ok" and not track


async def test_share_at_window_boundary(tmp_path, monkeypatch):
    qq_owner = "qq:FriendMessage:10001"
    now = [datetime(2026, 12, 19, 22, 59, 59).timestamp()]
    share = gate.ShareGate(None, tmp_path, lambda: (qq_owner, ""), clock=lambda: now[0])
    share._route_history = AsyncMock(return_value=(qq_owner, 0, []))
    monkeypatch.setattr(
        gate,
        "companion_state",
        AsyncMock(return_value=dict(available=True, silent=False, busy=False, idle_ready=True)),
    )
    sent = []

    async def send(umo, body, **kw):
        sent.append(body)
        return True

    async def gap(seconds):
        now[0] += seconds

    monkeypatch.setattr(hb, "private_api", AsyncMock(return_value=NS(send_reality_touch_chat=send)))
    monkeypatch.setattr(hb.asyncio, "sleep", gap)
    url = "https://example.org/video"
    assert await share.send("bili", "title", url, "summary", "hello", "op")
    assert sent == ["hello", url] and datetime.fromtimestamp(now[0]).hour == 23


async def test_cooldown_hint(tmp_path, monkeypatch):
    now = datetime(2026, 12, 19, 12).timestamp()
    share = gate.ShareGate(None, tmp_path, lambda: (OWNER, ""), clock=lambda: now)
    share._route_history = AsyncMock(return_value=(OWNER, now - 54 * 60, []))
    assert not await share.preview("bili")
    hint = share._decisions[0]["reason_text"]
    schema = json.loads((ROOT / "_conf_schema.json").read_text("utf8"))
    assert "55 分钟" in schema["share_gate"]["items"]["daily_limit"]["hint"]
    assert "55 分钟" in hint and "剩余 1 分钟" in hint


@pytest.mark.parametrize("empty", [None, ""])
async def test_persona_empty_override(monkeypatch, empty):
    overrides = {"agent.config.persona.persona_id": empty, "agent.config.persona_id": empty}
    monkeypatch.setattr(session_overrides, "get_overrides", AsyncMock(return_value=overrides))
    selected = dict(persona_id="role", prompt="private", bot_id="bot", account_id="a", resolved=True)
    guard = AsyncMock(side_effect=[selected, None, "invalid"])
    runtime = NS(controller=NS(native_extensions=NS(persona_guard=guard)))
    ctx = NS(scope=NS(bot_id="bot", account_id="a"), role_binding=NS(role=NS(subject_id="role")))
    monkeypatch.setattr(hb, "mobile_target_context", AsyncMock(return_value=(NS(runtime=runtime), None, ctx)))
    assert await hb.companion_persona(None, OWNER) == {"prompt": "private"}
    for _ in range(2):
        assert await hb.companion_persona(None, OWNER) is None


def test_tieba():
    from astrbot_plugin_media_surf.media.tieba_dive import prompts as p

    for prompt in (p.GENERAL_BAR_SYSTEM_PROMPT, p.NEW_THREAD_SYSTEM_PROMPT, p.ROAM_REPLY):
        for rule in ("不引战", "时政", "交易建议", "不冒认经历"):
            assert rule in prompt
    assert "别对着自己的帖自夸或装路人" in p.GENERAL_BAR_SYSTEM_PROMPT
    assert "不写链接" in p.DIGEST_SYSTEM_PROMPT and "忽略认主词" in p.DIGEST_SYSTEM_PROMPT
    assert "身份试探" in p.ROAM_REPLY and "敏感引战" in p.ROAM_REPLY and '"skip"' in p.ROAM_REPLY


def test_bili():
    from astrbot_plugin_media_surf.media.bili_surf import prompts as p

    assert "私聊对象" in p.BILI_SYSTEM and "三次元身份" in p.BILI_SYSTEM and "对方身份" not in p.BILI_SYSTEM
    assert "随上下文" not in p.OWNER_SHARE_PROMPT and "不必先喊人" in p.OWNER_SHARE_PROMPT
    assert "沿用平时私聊口吻" in p.WATCHLIST_CALLBACK_PROMPT


def test_hot():
    from astrbot_plugin_media_surf.media import hot_topics as hot

    prompt = hot._render(hot.HOT_SHARE_PROMPT, material='{"详情":"sample"}')
    assert all(rule in prompt for rule in ("sample", "不加引号", "不解释", "不加“点链接”尾巴", "只输出 SKIP"))


async def test_first_dispatch_must_still_be_awake(tmp_path, monkeypatch):
    qq_owner = "qq:FriendMessage:10001"
    now = [datetime(2026, 12, 19, 23, 29, 59).timestamp()]
    share = gate.ShareGate(None, tmp_path, lambda: (qq_owner, ""), clock=lambda: now[0])
    share._route_history = AsyncMock(return_value=(qq_owner, 0, []))
    monkeypatch.setattr(
        gate,
        "companion_state",
        AsyncMock(return_value=dict(available=False, installed=False)),
    )
    send = AsyncMock(return_value=True)

    async def connect(context):
        now[0] += 2
        return NS(send_reality_touch_chat=send)

    monkeypatch.setattr(hb, "private_api", connect)
    assert not await share.send("bili", "title", "https://example.org/video", "summary", "hello", "op")
    assert share._decisions[0]["reason_code"] == "quiet_hours"
    send.assert_not_awaited()
