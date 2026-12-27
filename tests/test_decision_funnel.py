"""Offline regression cases for autonomous screening, quota and chat isolation."""
import json
import sqlite3
import time
from datetime import datetime
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, Mock

import httpx
import pytest

from astrbot_plugin_media_surf.media import bilibili_evidence as ev
from astrbot_plugin_media_surf.media.bili_surf import integrations, service, store
from astrbot_plugin_media_surf.media.bili_surf.api import BiliAPI
from astrbot_plugin_media_surf.media.bili_surf.settings import normalize_settings
from astrbot_plugin_media_surf.media.core import decision_client as dc, llm_usage, surf_filter as sf
from astrbot_plugin_media_surf.media.core.config import PluginConfig
from astrbot_plugin_media_surf.media.core.types import VideoInfo
from astrbot_plugin_media_surf.media.douyin_surf import client, service as dy

BV = "BV1xx411c7mD"
POST = httpx.AsyncClient.post


@pytest.fixture(autouse=True)
def no_real_credentials(monkeypatch):
    for name in ("GOOGLE_API_KEY", "GEMINI_API_KEY"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(dc.httpx.AsyncClient, "post", AsyncMock(side_effect=AssertionError("unexpected HTTP")))


@pytest.mark.parametrize("image", [None, b"abc"])
async def test_decision_wire_usage(monkeypatch, tmp_path, image):
    source = dict(type="google_gemini", key=["demo-only"], enable=True)
    context = NS(get_config=lambda: {"provider_sources": [dict(source, enable=False, key=["disabled"]), source]})
    request = {}
    def respond(req):
        request.update(json.loads(req.content))
        request.update(url=str(req.url), key=req.headers["x-goog-api-key"], mime=req.headers["content-type"])
        return httpx.Response(200, json={"usage": {"total_input_tokens": 54, "total_output_tokens": 0},
            "answers": {"low": {"score": 0}, "high": {"score": 4}, "ad": {"noul": False},
                        "act": {"choice": "skip", "probabilities": {"skip": .94}}}})
    monkeypatch.setattr(dc.httpx.AsyncClient, "post", POST)
    monkeypatch.setenv("GOOGLE_API_KEY", "")
    monkeypatch.setenv("GEMINI_API_KEY", "")
    original = httpx.AsyncClient
    def transport(**kwargs):
        assert kwargs["proxy"] == "http://localhost:1234"
        assert not kwargs["follow_redirects"]
        return original(transport=httpx.MockTransport(respond))
    monkeypatch.setattr(dc.httpx, "AsyncClient", transport)
    monkeypatch.setattr(dc, "record_usage", lambda *a, **kw: llm_usage.record_usage(*a, **kw, directory=tmp_path))
    score = dict(type="score", instructions="评分", criteria=sf.LEVELS)
    questions = dict(low=score, high=score, ad=dict(type="noul", instructions="广告？"),
                     act=dict(type="choice", instructions="动作", criteria={"skip": "跳过", "watch": "看"}))
    result = await dc.decide(context, {"decision_model": "test-decision-model"}, "http://localhost:1234", "候选", questions, jpeg=image)
    assert result == {"low": 1, "high": 5, "ad": False, "act": "skip",
                      "probabilities": {"act": {"skip": .94}}}
    assert request["url"] == "https://generativelanguage.googleapis.com/v1beta/decisions"
    assert request["model"] == "test-decision-model" and request["key"] == "demo-only"
    assert request["mime"] == "application/json" and request["questions"] == questions
    assert request["input"] == ([dict(type="text", text="候选"), dict(type="image", data="YWJj",
                                 resolution="low", mime_type="image/jpeg")] if image else "候选")
    log = (tmp_path / "usage_log.jsonl").read_text("utf8")
    assert "demo-only" not in log
    usage = json.loads(log)
    assert (usage["purpose"], usage["total_in"], usage["out"]) == ("DECISION_API", 54, 0)


def worker(**opts):
    return NS(context=NS(), services=NS(config=PluginConfig()), settings=normalize_settings(opts),
              ask=AsyncMock(return_value='{"picked":[1,1,4,-1,"0"]}'))


@pytest.mark.parametrize("error", ["disabled", "timeout", "auth", "invalid"])
async def test_text_fallback_and_redaction(monkeypatch, caplog, error, tmp_path):
    monkeypatch.setattr(dc, "record_usage", lambda *a, **kw: llm_usage.record_usage(*a, **kw, directory=tmp_path))
    monkeypatch.setenv("GEMINI_API_KEY", "example-secret")
    post = AsyncMock()
    monkeypatch.setattr(dc.httpx.AsyncClient, "post", post)
    if error == "timeout":
        post.side_effect = TimeoutError("example-secret")
    else:
        post.return_value = httpx.Response(401 if error == "auth" else 200,
            request=httpx.Request("POST", dc.ENDPOINT), json={"answers": {"q0": {"score": 8}}})
    surf = worker(enable_decision_model=error != "disabled", decision_model="test-decision-model")
    pool = [{"title": "a"}, {"title": "b"}]
    assert await sf.select_batch(surf, "BILI", pool, {"examples": []}, 2) == [pool[1]]
    assert post.await_count == (error != "disabled")
    assert "example-secret" not in caplog.text + str(surf.ask.await_args)
    surf.ask.return_value = '{"picked":[]}'
    assert await sf.select_batch(surf, "BILI", pool, {"examples": []}, 1) == []


async def test_decision_routing(monkeypatch):
    resolve = Mock(return_value=["demo"])
    monkeypatch.setattr(integrations, "resolve_providers", resolve)
    monkeypatch.setattr(integrations, "chat_with_fallback", AsyncMock(return_value="ok"))
    monkeypatch.setattr(integrations, "with_persona", lambda *_: "")
    settings = normalize_settings(dict(decision_provider_id="fallback", search_provider_id="search", provider_id="base"))
    for p in ("BILI_EARLY", "BILI_PREFILTER", "DOUYIN_PREFILTER", "BILI_SEARCH"):
        assert await integrations.generate(None, settings, "", purpose=p) == "ok"
        assert resolve.call_args.args[1:] == ("search" if p == "BILI_SEARCH" else "fallback", "base")


def test_defaults_and_limits():
    for raw, expected in (({}, 5), ({"popular_max_candidates": 99}, 6), ({"popular_max_candidates": 1}, 4)):
        settings = normalize_settings(raw)
        assert settings["popular_max_candidates"] == expected
        assert settings["enable_decision_model"] and settings["decision_model"] == ""
        assert settings["decision_provider_id"] == "" and settings["source_popular"]


def bili(n=1, source="rcmd", **kwargs):
    return dict(dict(bvid=f"BV{n:010}", source=source, mid=str(n), title="星空", duration=60), **kwargs)


def test_bili_metrics():
    stat = dict(view=40000, coin=1, favorite=50, reply=10, danmaku=4)
    row = BiliAPI.candidate(dict(bvid=BV, stat=stat, pubdate=999, tname="游戏"), "popular")
    assert all(row[k] == v for k, v in stat.items())
    assert (row["source"], row["tname"], row["pubdate"]) == ("popular", "游戏", 999)


@pytest.mark.parametrize("attrs", [dict(view=30000, coin=59), dict(view=30000, coin=100, favorite=1600, danmaku=1),
                                   dict(desc="私信领取"), dict(duration=14), dict(mid="cold")])
def test_gates_and_exemptions(attrs):
    history = {"month": {"cold": (2, 4.5)}}
    row = bili(**attrs)
    assert sf.reject_bili(row, history, 100000)
    for extra in (dict(source="favorite"), dict(source="special")):
        assert not sf.reject_bili(dict(row, **extra), history, 100000)
    assert sf.reject_bili(dict(row, pubdate=99999), history, 100000) == ("view" not in attrs)
    assert not sf.reject_bili(bili(view=100000, coin=None), history, 100000)


@pytest.mark.parametrize("cap", [4, 5, 6])
def test_source_quota(cap):
    rows = [bili(k * 100 + i, source) for k, source in enumerate(("rcmd", "popular", "search", "following"))
            for i in range(1, 50)] + [bili(500, "favorite"), bili(501, "special")]
    pool = sf.bili_pool(rows, normalize_settings({"popular_max_candidates": cap}), {}, 100000)
    names = [r["source"] for r in pool]
    assert len(pool) == 80 and names[:2] == ["favorite", "special"] and names.count("popular") == cap
    counts = [names.count(n) for n in ("following", "search", "rcmd")]
    assert max(counts) - min(counts) <= 1


async def test_batch_quality_and_exploration(monkeypatch):
    pool = [bili(i, rank=1, explore=i == 2) for i in range(4)]
    answers = {f"{kind}{i}": v for i, values in enumerate([(5, 5, False), (5, 4, False),
                                                           (4, 2, False), (5, 5, True)])
               for kind, v in zip(("q", "t", "ad"), values)}
    call = AsyncMock(return_value=answers)
    monkeypatch.setattr(sf, "decide", call)
    surf = worker()
    assert await sf.select_batch(surf, "BILI", pool, {"examples": []}, 2) == [pool[0], pool[2]]
    assert len(call.await_args.args[-1]) == 12 and call.await_count == 1
    answers.update({f"ad{i}": True for i in range(4)})
    assert not await sf.select_batch(surf, "BILI", pool, {"examples": []}, 2)
    surf.ask.assert_not_awaited()


def test_old_database_upgrade_and_feedback(tmp_path):
    now = time.time()
    path = tmp_path / "bili_surf.sqlite3"
    conn = sqlite3.connect(path)
    conn.executescript(store._SCHEMA)
    conn.execute("INSERT INTO watch_memory VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
                 (BV, 1, now-50, "audio_only", "老记录", "", "", "旧片", "作者", 4,
                  json.dumps(dict(tname="科技", author_mid="12", tags=["天文"], source="following")), 0))
    conn.commit()
    conn.close()
    for _ in range(2):
        with store.SurfStore(tmp_path) as db:
            row = db.recall(bvid=BV)[0]
            assert row["objective_fact"] == "老记录" and row["source"] == "following" and row["tname"] == "科技"
    with store.SurfStore(tmp_path) as db:
        for n, days in enumerate((9, 31, 2), 1):
            db.record_watch(dict(bili(n), author_mid="12" if n < 3 else "8", watched_at=now-86400*days,
                                 evidence_level="audio_only", tname="科技", score=5 if n < 3 else 9, tags=["天文"]))
        db.add_action("share", BV, operation_key=f"share:{BV}:1", payload={})
        db.owner_reply(BV, 1)
        feedback = db.feedback(now)
        assert feedback["month"]["12"] == (2, 4.5)
        assert feedback["author"]["12"] == (1, 4.6)
        assert feedback["tag"]["天文"] == feedback["section"]["科技"] == (2, 6.8)
        assert len(feedback["examples"]) == 2
        db.record_skip(BV, 1, "", "", "迟到")
        assert db.watch_count(0) == 4 and db.recall(bvid=BV)[0]["objective_fact"] == "老记录"


@pytest.mark.parametrize("surf,force,decision,strong,subtitle,expensive", [
    (False, False, "skip", False, True, True), (True, True, "skip", False, True, True),
    (True, False, "skip", False, True, False), (True, False, "watch", False, True, False),
    (True, False, "watch", True, True, True), (True, False, "watch", False, False, True),
    (True, False, "deep_watch", False, True, True)])
async def test_read_video_dispatch(tmp_path, monkeypatch, surf, force, decision, strong, subtitle, expensive):
    w = worker()
    w.services.http_client = object()
    reader = ev.BilibiliEvidence(NS(services=w.services, closed=False))
    info = VideoInfo(BV, "动画短片" if strong else "讲座", duration=100, raw={"cid": 123})
    monkeypatch.setattr(ev, "get_video_info", AsyncMock(return_value=info))
    monkeypatch.setattr(ev, "get_hot_comments", AsyncMock(return_value=()))
    monkeypatch.setattr(ev, "_read_danmaku", AsyncMock(return_value=[]))
    monkeypatch.setattr(ev, "_preview_board", AsyncMock(return_value=(b"testjpeg", [])))
    monkeypatch.setattr(ev, "decide", AsyncMock(return_value={"action": decision, "probabilities": {"action": {"skip": .9}}}))
    reader._read_transcript = AsyncMock(return_value=("字幕内容" * 50, "platform_subtitle", []) if subtitle
                                       else ("", "metadata_only", []))
    reader._official_summary = AsyncMock(return_value="摘要")
    reader._read_media = AsyncMock(return_value=None)
    result = await reader._read_video((BV, 1), "", "", event=None, detail=False, strategy="auto_funnel",
        force_visual=force, frame_limit=4, max_duration=500, cache_key=None, surf=surf, surf_worker=w,
        storyboard_path=tmp_path / "board.jpg" if surf else None)
    assert reader._read_media.await_count == int(expensive)
    assert ev.decide.await_count == int(surf and not force)
    if surf and not force:
        assert ev.decide.await_args.kwargs["jpeg"] == b"testjpeg"
    assert bool(result.get("early_exit")) == (surf and not force and decision == "skip")


@pytest.mark.parametrize("ads", [True, False])
async def test_deterministic_early_exit(monkeypatch, ads):
    w = worker()
    reader = ev.BilibiliEvidence(NS(services=w.services))
    monkeypatch.setattr(ev, "decide", AsyncMock())
    monkeypatch.setattr(ev, "_preview_board", AsyncMock())
    segments = [dict(text="广告时间，领券下单", start=1, end=45)] if ads else []
    comments = [] if ads else ["营销号", "避雷", "标题党"]
    action, reason = await reader._judge(VideoInfo(BV, "", duration=100), ("", "", segments), "",
                                         comments, w, "auto_funnel")
    assert action == "skip" and reason
    ev.decide.assert_not_awaited()
    ev._preview_board.assert_not_awaited()


async def test_early_text_fallback_and_bad_response(monkeypatch):
    w = worker(enable_decision_model=False)
    reader = ev.BilibiliEvidence(NS(services=w.services))
    args = (VideoInfo(BV, "", duration=100), ("", "", []), "", [], w, "auto_funnel")
    w.ask.return_value = '{"action":"skip"}'
    assert (await reader._judge(*args))[0] == "skip"
    w.ask.return_value = "no answer"
    assert (await reader._judge(*args))[0] == "deep_watch"


async def test_skip_seen_without_quota_or_recall(tmp_path):
    w = object.__new__(service.BiliSurf)
    w.settings = normalize_settings({"enabled": True})
    read = AsyncMock(return_value={"early_exit": True, "early_exit_reason": "广告", "tname": "科技"})
    w.services = NS(config=PluginConfig(), discussion=NS(read_video=read))
    w.ask = AsyncMock()
    with store.SurfStore(tmp_path) as db:
        w.db = db
        assert await w._watch(BV, 1, candidate={"source": "popular"}) is None
        assert db.seen(BV) and not db.watch_count(0) and not db.recall()
        assert tuple(db.conn.execute("SELECT source,tname,early_exit,early_exit_reason FROM seen_videos").fetchone()
                     ) == ("popular", "科技", 1, "广告")
        w.ask.assert_not_awaited()
        db.record_watch({"bvid": BV, "score": 8, "evidence_level": "visual_only"})
        assert db.watch_count(0) == 1
        assert db.conn.execute("SELECT early_exit FROM seen_videos").fetchone()[0] == 0


@pytest.mark.parametrize("scores,expected", [([8.5, 4, 9.5], 9.5), ([8, 4, 6], None)])
async def test_one_best_share(tmp_path, monkeypatch, scores, expected):
    w = object.__new__(service.BiliSurf)
    w.settings = normalize_settings({"enabled": True, "share_enabled": True})
    w.plugin = NS(share_gate=object())
    w._quiet = AsyncMock(return_value=False)
    w._discover = AsyncMock(return_value=[bili(i) for i in range(3)])
    w._watch = AsyncMock(side_effect=[dict(score=s, worth_share_owner=True, bvid=bili(i)["bvid"],
                                          aid="", author_mid="1") for i, s in enumerate(scores)])
    w._highlight = AsyncMock()
    w._share = AsyncMock()
    monkeypatch.setattr(service, "select_batch", AsyncMock(return_value=w._discover.return_value))
    with store.SurfStore(tmp_path) as db:
        w.db = db
        assert await w._round() == "watched:3"
        assert w._share.await_count == int(expected is not None)
        if expected:
            assert w._share.await_args.args[1]["score"] == expected


@pytest.mark.parametrize("flags", [{"anchor_info": {"type": 3}}, {"is_commerce": 1},
                                  {"desc": "小黄车下单"}])
def test_douyin_gates(flags):
    row = client.candidate(dict(aweme_id="12345", author={"uid": 21}, **flags))
    assert row["author_uid"] == "21" and sf.reject_douyin(row, {})
    assert sf.reject_douyin(client.candidate(dict(aweme_id="22222", author_uid="21")), {"month": {"21": (2, 4)}})
    low_eng = client.candidate(dict(aweme_id="33333", author={"uid": 21},
                                    statistics={"digg_count": 5000, "collect_count": 0, "share_count": 1, "comment_count": 0}))
    normal = client.candidate(dict(aweme_id="33334", author={"uid": 21},
                                   statistics={"digg_count": 5000, "collect_count": 100, "share_count": 100, "comment_count": 100}))
    assert sf.douyin_rank(low_eng, normalize_settings({}), {}) < sf.douyin_rank(normal, normalize_settings({}), {})


@pytest.mark.parametrize("shrink", [True, False])
async def test_douyin_only_selected_downloads(monkeypatch, tmp_path, shrink):
    w = worker()
    w._quiet = AsyncMock(return_value=False)
    plugin = NS(surf=w, _services=NS(data_dir=tmp_path), _terminating=False,
                _raw_config={"douyin_surf": {"enabled": True, "per_round_limit": 2}})
    surf = dy.DouyinSurf(plugin)
    now = datetime(2026, 4, 1, 12).astimezone()
    monkeypatch.setattr(dy, "schedule_times", lambda *_: [now])
    url = "https://media.douyinvod.com/demo.mp4"
    video = dict(duration=9000, play_addr={"url_list": [url]})
    surf.read = AsyncMock(return_value=[dict(aweme_id=str(i), author_uid=str(uid), video=video,
                        is_commerce=i == 10004, desc="示例") for i, uid in enumerate([1, 1, 2, 3, 4], 10001)])
    surf.watch = AsyncMock(return_value=None)
    async def choose(_, platform, pool, history, limit):
        assert [row["id"] for row in pool] == ["10001", "10003", "10005"]
        assert limit == 2
        if shrink:
            surf.limit = 1
            return pool[1:]
        return pool[1:2]
    monkeypatch.setattr(dy, "select_batch", choose)
    await surf.tick(now)
    surf.watch.assert_awaited_once_with(url, "示例", clip_id="10003")


async def test_following_retains_identity_and_age():
    api = object.__new__(BiliAPI)
    modules = dict(module_author=dict(mid=17, name="创作者", pub_ts=9000),
                   module_dynamic={"major": {"archive": {"bvid": BV, "duration_text": "00:10"}}})
    api.read = AsyncMock(return_value={"items": [{"modules": modules}]})
    row = api.candidate((await api.source("following"))[0], "following")
    assert (row["mid"], row["author"], row["pubdate"], row["duration"]) == ("17", "创作者", 9000, 10)
    assert sf.reject_bili(row, {}, 9010)


async def test_comments_strip_author_and_negation(monkeypatch):
    w = worker(enable_decision_model=False)
    w.ask.return_value = '{"action":"deep_watch"}'
    reader = ev.BilibiliEvidence(NS(services=w.services))
    comments = ["营销号（赞 5）：没有广告", "甲（赞 2）：这不是广告", "乙（赞 1）：广告都没有"]
    action, _ = await reader._judge(VideoInfo(BV, "", duration=100), ("", "", []), "", comments, w, "auto_funnel")
    assert action == "deep_watch"
    assert all("营销号" not in arg for arg in w.ask.await_args.args)


async def test_socks_redaction(monkeypatch):
    from astrbot_plugin_media_surf.media import daily_brief_web
    monkeypatch.setenv("GEMINI_API_KEY", "example")
    monkeypatch.setattr(daily_brief_web, "fallback_proxy", lambda _: "socks5://user:private@localhost:1234")
    client_type = Mock(side_effect=TimeoutError)
    monkeypatch.setattr(dc.httpx, "AsyncClient", client_type)
    assert await dc.decide(None, {"decision_model": "test-decision-model"}, "", "x", {}) is None
    auth = client_type.call_args.kwargs["proxy"].raw_auth
    assert auth == (b"user", b"private") and "private" not in repr(auth)


def test_disabled_provider_is_not_used():
    src = dict(id="g", type="google_gemini", key=["demo"])
    cfg = {"provider_sources": [src], "provider": [dict(provider_source_id="g", enable=False)]}
    assert dc._key(NS(get_config=lambda: cfg)) == ""
    cfg["provider"][0]["enable"] = True
    assert dc._key(NS(get_config=lambda: cfg)) == "demo"


def test_concurrent_quota_claims(tmp_path):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier
    ready = Barrier(2)
    def record(db, n):
        ready.wait(timeout=3)
        return db.record_watch(dict(bili(n), score=9, evidence_level="audio_only"), day_start=0, daily_limit=1)
    with store.SurfStore(tmp_path) as first, store.SurfStore(tmp_path) as second, ThreadPoolExecutor(2) as pool:
        first.record_skip("skip", 1, "following", "故事", "广告")
        jobs = [pool.submit(record, db, n) for n, db in enumerate((first, second))]
        assert sorted(f.result(timeout=8) for f in jobs) == [False, True]
        assert first.watch_count(0) == second.watch_count(0) == 1


async def test_reply_feedback_is_owner_only():
    w = object.__new__(service.BiliSurf)
    w.settings = normalize_settings({"enabled": True})
    w._is_owner = lambda umo: umo == "owner"
    w.db = NS(owner_reply=Mock())
    reply = type("Reply", (), {"message_str": "https://www.bilibili.com/video/" + BV})()
    event = NS(get_group_id=lambda: "", get_messages=lambda: [reply], unified_msg_origin="other")
    await w.observe_share_reply(event)
    w.db.owner_reply.assert_not_called()
    event.unified_msg_origin = "owner"
    await w.observe_share_reply(event)
    w.db.owner_reply.assert_called_once_with(BV, 1)


@pytest.mark.parametrize("kind,keys", [("googlegenai_chat_completion", [" ", " demo "]), ("google_gemini", " demo ")])
async def test_decision_selected_gateway(monkeypatch, kind, keys):
    source = dict(id="gateway", type=kind, key=keys, api_base="https://gateway.invalid/api/v1/",
                  proxy="http://localhost:8080")
    cfg = dict(provider_sources=[source], provider=[dict(id="chosen", provider_source_id="gateway")])
    monkeypatch.setenv("GOOGLE_API_KEY", "unused")
    client = AsyncMock()
    client.__aenter__.return_value = client
    client.post.return_value = httpx.Response(200, request=httpx.Request("POST", dc.ENDPOINT),
                                              json={"answers": {"quality": {"score": 2.5}}})
    factory = Mock(return_value=client)
    monkeypatch.setattr(dc.httpx, "AsyncClient", factory)
    monkeypatch.setattr(dc, "record_usage", Mock())
    result = await dc.decide(NS(get_config=lambda: cfg), {"decision_provider_id": "chosen", "decision_model": "test-decision-model"}, "", "test",
                             {"quality": dict(type="score", criteria=sf.LEVELS)})
    assert result == {"quality": 4}
    assert factory.call_args.kwargs["proxy"] == source["proxy"]
    assert client.post.await_args.args == ("https://gateway.invalid/api/v1beta/decisions",)
    assert client.post.await_args.kwargs["headers"]["Authorization"] == "Bearer demo"


@pytest.mark.parametrize("value,expected", [(0.1, 1), (1.49, 2), (3.7, 5), (4.0, 5)])
def test_decision_weighted_bands(value, expected):
    assert dc._answer(dict(type="score", criteria=sf.LEVELS), value) == expected


@pytest.mark.parametrize("value", [True, -0.01, 4.01, float("nan")])
def test_decision_rejects_invalid_bands(value):
    with pytest.raises(ValueError):
        dc._answer(dict(type="score", criteria=sf.LEVELS), value)


@pytest.mark.parametrize("directory", [None, ""])
async def test_decision_missing_data_path(monkeypatch, directory):
    from astrbot.core.utils import astrbot_path

    monkeypatch.setattr(astrbot_path, "get_astrbot_data_path", lambda: directory)
    monkeypatch.setattr(dc, "_warn_after", 0)
    monkeypatch.setattr(dc, "time", NS(monotonic=Mock(side_effect=[1, 300, 301])))
    warning = Mock()
    monkeypatch.setattr(dc.logger, "warning", warning)
    for count in (1, 1, 2):
        assert await dc.decide(None, {"decision_model": "test-decision-model"}, "", "test", {}) is None
        assert warning.call_count == count
    dc.httpx.AsyncClient.post.assert_not_awaited()
