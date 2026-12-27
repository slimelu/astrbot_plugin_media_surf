"""Offline tests. Nothing here uses a login or sends a network request."""
import asyncio
import json
import shutil
import subprocess
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, Mock

import pytest

from astrbot_plugin_media_surf.media.tieba_dive import jobs, roam, tieba, webui
from astrbot_plugin_media_surf.media.tieba_dive.service import TiebaConfig
from astrbot_plugin_media_surf.media.tieba_dive.store import Store
from astrbot_plugin_media_surf.media.tieba_dive.wire import field


DAY = 86400
BAR = "相机"
GOOD = dict(rules=True, safe=True, interest=True, probabilities=dict(rules=0.95, safe=0.95, interest=0.95))
INFO = tieba.ForumInfo("17", BAR, 30000, 600000, "兴趣", "摄影", "拍风景")


def threads(now):
    return [dict(tid=str(n), bar=BAR, title="吧规" if n == 1 else f"拍星轨 {n}",
                 pinned=n == 1, last_time=now - 10, uid="u", first_pid="10")
            for n in range(1, 9)]


def posts(tid):
    return [dict(pid="10", floor=1, uid="u", text="本吧允许AI，文明交流" if tid == "1" else "今晚天晴拍银河",
                 images=[]),
            dict(pid="11", floor=2, uid="v", text="带上三脚架", like_count=8),
            dict(pid="12", floor=3, uid="w", text="记得关防抖", like_count=22)]


@pytest.fixture
def dive(tmp_path, monkeypatch):
    cfg = TiebaConfig({"tieba_dive": dict(enabled=True, ENABLE_ROAM=True, ROAM_MAX_ACTIVE_BARS=1, ENABLE_LIKE=True, ENABLE_REPLY=True,
                      BARS=["常驻"], PRIVATE_TERMS=["私聊词", "梦境词"], VERIFY_DELAY_SECONDS=1)})
    client = NS(public_forum=AsyncMock(return_value=(INFO, threads(time.time()))),
                public_posts=AsyncMock(side_effect=lambda tid, **kw: (posts(tid), True)),
                agree=AsyncMock(), reply=AsyncMock(return_value={"pid": "125"}),
                tbs=AsyncMock(return_value="test"), notifications=AsyncMock(return_value=[]),
                public_visible=AsyncMock(), sign=AsyncMock(), follow=AsyncMock(),
                create_thread=AsyncMock(), upload_image=AsyncMock())
    with Store(tmp_path, {}) as store:
        store.seed_roam([(BAR, "park")])
        runner = jobs.Dive(store, client, NS(), cfg, host_data=tmp_path, media_data=tmp_path)
        runner.account, runner.auth_status = {"uid": "self"}, "ok"
        runner.model = AsyncMock(return_value='{"action":"reply","content":"三脚架下挂个包也能稳点"}')
        runner.pause = AsyncMock()
        runner.health = AsyncMock()
        runner.image_for_post = AsyncMock()
        runner.materials = AsyncMock()
        monkeypatch.setattr(jobs, "decide", AsyncMock(return_value=None))
        monkeypatch.setattr(jobs, "fetch_images", AsyncMock(return_value=[]))
        monkeypatch.setattr(tieba, "_raw_request", AsyncMock(side_effect=AssertionError))
        yield runner


def mature(dive):
    assert dive.store.observe_roam(BAR, INFO, time.time() - DAY - 10, 3, verified=True) == "lurk"


def verdict(choice="text_floor", probability=.96, like=True):
    return dict(like=like, choice=choice, probabilities={"choice": {choice: probability}})


async def test_directory_cache_and_sources_no_credentials(dive, monkeypatch):
    calls = []
    async def read(session, method, url, **kwargs):
        calls.append(url)
        assert method == "GET" and session is anon and set(kwargs) == {"params"}
        if url.endswith("forumclass"):
            return '<a href="/f/index/forumpark?pcn=兴趣&amp;cn=摄影">相机</a>'.encode()
        if url.endswith("forumpark"):
            assert kwargs["params"] == {"pcn": "兴趣", "cn": "摄影"}
            return ''.join(f'<a href="/f?kw={b}">x</a>' for b in ["花卉", "慢跑", "修图", "赌博", "梦境词"]).encode()
        return json.dumps({"topic_list": [{"topic_name": "风景", "forum_name": "云彩", "keyword": "梦境词"},
                                          {"topic_name": "隔壁观星吧"}]}).encode()

    anon = object()
    monkeypatch.setattr(tieba, "anonymous_session", lambda *args: anon)
    monkeypatch.setattr(tieba, "_raw_request", read)
    assert roam.mentions("隔壁 镜头 吧，也去看看") == ["镜头"]
    for now in (1, DAY, 7 * DAY + 1):
        await roam.discover(dive.store, now, ["镜头"], set(), dive.prompt_secrets())
    assert sum(x.endswith("forumclass") for x in calls) == 2
    rows = dive.store.roam_bars()
    assert {r["source"] for r in rows} == {"park", "mention", "hot", "seed"}
    assert 0 < sum(r["source"] == "hot" for r in rows) <= len(rows) / 5
    assert not {"赌博", "梦境词"}.intersection(r["bar_name"] for r in rows)
    with pytest.raises(ValueError):
        await tieba.public_directory("park", ("兴趣", "私聊词"))
    assert len(calls) == 8


@pytest.mark.parametrize("kind", ["park", "classes", "hot"])
async def test_directory_failure_is_sanitized(dive, kind, monkeypatch, caplog):
    monkeypatch.setattr(tieba, "anonymous_session", Mock())
    monkeypatch.setattr(tieba, "_raw_request", AsyncMock(side_effect=TimeoutError("fake-secret")))
    assert not any(await tieba.public_directory(kind, ("兴趣", "摄影")))
    assert "fake-secret" not in caplog.text


async def test_public_protobuf_has_no_cookie_or_device(dive, monkeypatch):
    anon = object()
    monkeypatch.setattr(tieba, "anonymous_session", lambda: anon)
    client = tieba.TiebaClient("device-canary", {"BDUSS": "session-canary", "STOKEN": "token-canary"})
    forum = b"".join(field(n, v) for n, v in [(1, 17), (2, BAR), (3, "兴趣"), (4, "摄影"),
                                              (8, "拍风景"), (9, 30000), (11, 600000)])
    data = field(2, forum) + field(7, field(1, 6) + field(3, "吧规") + field(9, 1))
    calls = []

    async def read(session, method, url, **kwargs):
        assert session is anon and "cookies" not in kwargs
        body = kwargs["data"]._fields[0][-1]
        assert b"canary" not in body
        calls.append(url)
        if "/frs/" in url:
            return field(2, data)
        page = field(4, 1) + field(5, 1)
        return field(2, field(8, field(1, 6)) + field(6, field(1, 10) + field(3, 1)) + field(3, page))

    monkeypatch.setattr(tieba, "_raw_request", read)
    info, rows = await client.public_forum(BAR)
    assert info == INFO and rows[0]["pinned"] and not client._fids
    assert (await client.public_posts("6"))[1] is True
    assert len(calls) == 2 and not client._session


@pytest.mark.parametrize("size,age,count,ok", [(999, 0, 6, False), (500001, 0, 5, True),
                                               (1000, 7 * DAY + 1, 5, False), (3000, 0, 4, False),
                                               (1000, 0, 5, True), (500000, 0, 5, True)])
def test_active_filter(size, age, count, ok):
    from dataclasses import replace
    rows = threads(1000000 - age)[1:count + 1]
    assert bool(roam.active_threads(replace(INFO, member_count=size), rows, BAR, 1000000)) is ok


@pytest.mark.parametrize("bad", ["吧务政治", "地域对立", "宗教", "色情", "网赌", "交易", "引流", "饭圈",
                                 "常驻", "私聊词", "梦境词", "BDUSS", "摄影1234567", "x<script>"])
def test_banned_source(dive, bad):
    assert not roam.allowed(bad, dive.roam_excluded(), dive.prompt_secrets())


@pytest.mark.parametrize("case", ["empty", "no_pin", "ban", "model_offline", "invalid", "not_allowed",
                                  "no_detail", "incomplete", "other", "blocked", "off", "post_offline"])
async def test_fail_closed(dive, case):
    mature(dive)
    dive.store.save_bar_rules(BAR, "", "", time.time())
    jobs.decide.side_effect = [GOOD, verdict()]
    if case == "empty":
        dive.client.public_posts.side_effect = lambda tid: ([dict(posts(tid)[0], text="")], True)
    elif case == "no_pin":
        dive.client.public_forum.return_value = INFO, threads(time.time())[1:]
    elif case == "ban":
        dive.client.public_posts.side_effect = lambda tid: ([dict(posts(tid)[0], text="禁止 AI 发言")], True)
    elif case == "model_offline":
        jobs.decide.side_effect = [None]
    elif case == "invalid":
        jobs.decide.side_effect = [dict(safe=True, interest=True)]
    elif case == "not_allowed":
        jobs.decide.side_effect = [dict(GOOD, rules=False)]
    elif case == "no_detail":
        dive.client.public_posts.side_effect = TimeoutError()
    elif case == "incomplete":
        dive.client.public_posts.side_effect = lambda tid: (posts(tid), False)
    elif case == "other":
        dive.client.public_posts.side_effect = lambda tid: ([dict(posts(tid)[0], pid="88")], True)
    elif case == "blocked":
        dive.config["ROAM_BLOCKED_BARS"] = [BAR]
        dive.config["ROAM_MAX_ACTIVE_BARS"] = 0
    elif case == "off":
        dive.config["ENABLE_ROAM"] = False
    elif case == "post_offline":
        jobs.decide.side_effect = [GOOD, None]
    await dive.roam_round(manual=True)
    dive.client.agree.assert_not_called()
    dive.client.reply.assert_not_called()
    dive.model.assert_not_called()


async def test_lurk_like_only_after_full_read(dive):
    jobs.decide.side_effect = [GOOD, {"like": True}, {"like": False}]
    await dive.roam_round(manual=True)
    await dive.roam_round(manual=True)
    assert dive.store.roam_bars()[0]["state"] == "lurk"
    dive.client.agree.assert_awaited_once()
    assert dive.client.agree.await_args.kwargs["token"] == "test"
    assert dive.store.has_claimed("roam_read", dive.client.agree.await_args.args[0])
    dive.client.reply.assert_not_called()
    dive.model.assert_not_called()
    assert not dive.store.reserve_roam_like(BAR, "unread", time.time(), time.time(), 5, 25)


@pytest.mark.parametrize("choice,probability,parent", [("text_floor", .85, None), ("text_sub", .9, "12"),
                                                       ("skip", 1, False)])
async def test_precision_reply_and_isolation(dive, choice, probability, parent):
    mature(dive)
    if parent:
        dive.client.reply.return_value = {"pid": parent, "spid": "13"}
    def read(tid, **kw):
        data = posts(tid)
        if tid != "1":
            data[0]["images"] = ["first", "second"]
        return data, True

    dive.client.public_posts.side_effect = read
    jobs.decide.side_effect = [GOOD, verdict(choice, probability, like=False)]
    jobs.fetch_images.return_value = ["data:image/jpeg;base64,YWJj"]
    await dive.roam_round(manual=True)
    jobs.fetch_images.assert_awaited_once_with(["first"])
    check, single = jobs.decide.await_args_list
    assert check.kwargs["jpeg"] is None and single.kwargs["jpeg"] == b"abc"
    assert single.args[1].get("decision_model", "") == ""
    assert list(single.args[4]["choice"]["criteria"]) == ["skip", "text_floor", "text_sub"]
    assert dive.allowed_bars() == ("常驻",)
    for method in (dive.image_for_post, dive.client.upload_image, dive.client.sign, dive.client.follow,
                   dive.client.create_thread, dive.materials, dive.client.agree):
        method.assert_not_called()
    if parent is False:
        dive.client.reply.assert_not_called()
        return
    prompt, system, purpose = dive.model.await_args.args
    assert purpose == "ROAM" and "路人" in system and "本吧允许" in prompt
    assert json.loads(prompt)["当帖高赞回复"] == ["记得关防抖", "带上三脚架"]
    assert all(s not in prompt for s in ("常驻", "熟脸", "旧闻", "私聊词", "梦境词", "画册"))
    assert dive.client.reply.await_args.kwargs["parent_pid"] == parent
    assert "image_info" not in dive.client.reply.await_args.kwargs
    assert dive.store.count("roam_reply", time.time()) == 1
    assert not dive.store.due(time.time() + 590)
    assert len(dive.store.due(time.time() + 610)) == 1
    assert not dive.store.search_digests_semantic("银河", [], resident_reply=True)
    assert dive.store.search_digests_semantic("银河", [])[0]["bar"] == BAR


def test_observation_double_gate_and_maximum(dive):
    store = dive.store
    store.seed_roam([("数码", "park"), ("游戏", "park"), ("动画", "park")])
    now = time.time()
    assert store.observe_roam(BAR, INFO, now, 3, verified=True) == "lurk"
    assert store.observe_roam(BAR, INFO, now + 4 * 3600 - 1, 3, verified=True) == "lurk"
    assert store.observe_roam(BAR, INFO, now + 4 * 3600, 3, verified=True) == "mingle"
    assert store.observe_roam(BAR, INFO, now + 4 * 3600 + 1, 3, "未通过", verified=True) == "lurk"
    assert store.observe_roam(BAR, INFO, now + 4 * 3600 + 2, 3, verified=True) == "lurk"
    for bar in ["数码", "游戏", "动画"]:
        store.observe_roam(bar, INFO, now, 3, verified=True)
    assert sum(r["state"] == "lurk" for r in store.roam_bars()) == 3
    assert store.reconcile_roam(now, 1, set())
    assert sum(r["state"] == "lurk" for r in store.roam_bars()) == 1


def reserve(store, bar, tid, now):
    return store.reserve_reply("roam:" + tid, tid, "person", (60, 20, 20), now, bar=bar, roam=(now, 99))


def test_concurrent_limits_and_migration(dive):
    store = dive.store
    now = time.time()
    bars = ["Bird", "相机", "花卉", "星空", "动漫"]
    store.seed_roam([(b, "park") for b in bars])
    for bar in bars:
        assert store.observe_roam(bar, INFO, now - DAY, 5, verified=True) == "lurk"
        assert store.observe_roam(bar, INFO, now, 5, verified=True) == "mingle"
    assert not reserve(store, "Bird", "1", now)
    for n in range(30):
        assert store.mark_roam_read(str(n), now, "Bird")
    assert reserve(store, "Bird", "0", now)
    assert reserve(store, "bird", "1", now)
    assert reserve(store, "Bird", "2", now)
    assert not reserve(store, "bird", "3", now)
    assert not store.mark_roam_read("1", now, "Bird")
    store.save_digest(now, "旧见闻", bar="常驻")
    with Store(store.path.parent, {}) as reopened, ThreadPoolExecutor(max_workers=8) as pool:
        stores = [store, reopened]
        assert reopened.search_digests_semantic("旧见闻", [])[0]["bar"] == "常驻"
        likes = list(pool.map(lambda i: stores[i % 2].reserve_roam_like(bars[i % 5], str(i), now, now, 99, 25),
                              range(30)))
        replies = list(pool.map(lambda i: reserve(stores[i % 2], bars[i % 5], str(i), now), range(4, 30)))
        assert sum(likes) == 15 and sum(replies) == 9
        assert store.count("roam_reply", now) == 12 and store.count("roam_like", now) == 15
        assert not store.count("roam_reply", now + DAY)


async def test_verify_first_and_second_invisible(dive):
    now = time.time()
    store = dive.store
    dive.client.public_visible.return_value = False
    for n in range(2):
        tid = str(n + 1)
        assert store.observe_roam(BAR, INFO, now - DAY, 3, verified=True) == "lurk"
        assert store.observe_roam(BAR, INFO, now, 3, verified=True) == "mingle"
        store.mark_roam_read(tid, now, BAR)
        assert reserve(store, BAR, tid, now)
        store.finish_reply("roam:" + tid, "sent", "hello", "10", due=now + 600)
        await dive.verify_due(now + 599)
        assert store.roam_bars()[0]["state"] == "mingle"
        await asyncio.gather(dive.verify_due(now + 600), dive.verify_due(now + 600))
        row = store.roam_bars()[0]
        assert row["delete_count"] == n + 1
        if n == 0:
            assert row["state"] == "cooldown"
            assert row["next_allowed_at"] == pytest.approx(now + 600 + 7 * DAY, abs=.01, rel=0)
            assert not store.observe_roam(BAR, INFO, now + 7 * DAY, 3)
            now = row["next_allowed_at"] + DAY
            store.reconcile_roam(now - DAY, 3, set())
        else:
            assert row["state"] == "blocked"
            assert store.breaker_until == now + 600 + 43200
            assert not store.observe_roam(BAR, INFO, now + DAY * 60, 3)


@pytest.mark.parametrize("text", ["滚出本吧", "傻逼机器人滚", "本吧禁止机器人", "吧务警告：违规", "吧主提醒"])
async def test_no_argument_or_retry_after_notice(dive, text):
    mature(dive)
    dive.client.notifications.return_value = [dict(kind="replyme", bar=BAR, text=text, uid="other",
                                                   tid="5", pid="7", timestamp=time.time())]
    assert await dive.due_notices(manual=True) == []
    assert dive.store.roam_bars()[0]["state"] == "cooldown"
    dive.client.notifications.return_value = [dict(kind="replyme", bar=BAR, text=text, uid="other",
                                                   tid="5", pid="8", timestamp=time.time())]
    assert await dive.due_notices(manual=True) == []
    assert dive.store.roam_bars()[0]["state"] == "blocked"
    assert not dive.pending_notices
    dive.client.reply.assert_not_called()
    assert dive.store.reset_roam(BAR)
    await dive.due_notices(manual=True)
    assert dive.store.roam_bars()[0]["state"] == "candidate"


@pytest.mark.parametrize("reason", ["blocked", "disabled", "breaker", "empty", "promoted", "changed_account"])
async def test_change_during_token_fetch(dive, reason):
    mature(dive)
    jobs.decide.side_effect = [GOOD, verdict()]
    async def token(**kwargs):
        if reason == "blocked":
            dive.store.block_roam(BAR, "test")
        elif reason == "disabled":
            dive.config["ENABLE_ROAM"] = False
        elif reason == "breaker":
            dive.store.breaker(time.time() + 1800)
        elif reason == "empty":
            dive.config["BARS"] = []
        elif reason == "promoted":
            dive.config["BARS"].append(BAR)
        else:
            dive.account = dict(uid="changed")
        return "demo"
    dive.client.tbs.side_effect = token
    await dive.roam_round(manual=True)
    dive.client.agree.assert_not_called()
    dive.client.reply.assert_not_called()


@pytest.mark.parametrize("case", ["risk", "timeout", "forbidden", "continuation", "redacted", "ambiguous"])
async def test_safety_and_single_attempt(dive, case):
    mature(dive)
    jobs.decide.side_effect = [GOOD, verdict()]
    if case == "risk":
        dive.client.agree.side_effect = tieba.RiskError(429)
    elif case == "timeout":
        dive.client.agree.side_effect = TimeoutError()
    elif case == "forbidden":
        dive.model.return_value = '{"action":"reply","content":"私聊词","image":"x"}'
    elif case == "continuation":
        def read(tid):
            p = posts(tid)
            p[2]["text"] = "禁止自动回复"
            return p, True
        dive.client.public_posts.side_effect = read
    elif case == "redacted":
        dive.client.public_forum.return_value[1][2]["title"] = "私聊词 12345678 梦境词"
    elif case == "ambiguous":
        jobs.decide.side_effect = [dict(GOOD, probabilities={"rules": .5})]
    await dive.roam_round(manual=True)
    if case == "redacted":
        assert all(word not in jobs.decide.await_args_list[0].args[3] for word in ("私聊词", "梦境词", "12345678"))
        return
    dive.client.reply.assert_not_called()
    if case in ("risk", "timeout"):
        dive.client.agree.assert_awaited_once()
        assert (dive.store.breaker_until > time.time() + 1700) == (case == "risk")
    if case in ("continuation", "ambiguous"):
        dive.client.agree.assert_not_called()


async def test_webui_and_config(dive, monkeypatch):
    ui = webui.WebUI(NS(dive=dive, config=dive.config, lifecycle=asyncio.Lock()))
    assert {(p, m) for p, m, _ in ui.routes if p == "roam"} == {("roam", "GET"), ("roam", "POST")}
    monkeypatch.setattr(webui, "ok", lambda data: data)
    monkeypatch.setattr(webui, "error_response", lambda *a, **kw: "error")
    request = NS(json=AsyncMock())
    monkeypatch.setattr(webui, "request", request)
    async def manage(action, bar=BAR):
        request.json.return_value = dict(bar=bar, action=action)
        return await ui.manage_roam()
    assert await manage("promote", "<script>") == "error"
    assert await manage("block") != "error"
    row = (await ui.get_roam())["bars"][0]
    assert row["state"] == "blocked" and "fid" not in row
    assert await manage("promote") == "error"
    assert await manage("unblock") != "error"
    assert await manage("promote") != "error"
    assert dive.config.root["tieba_dive"]["BARS"] == ["常驻", BAR]
    assert not (await ui.get_roam())["bars"]
    assert not webui.valid_setting("ROAM_DAILY_LIKE_LIMIT", 16)
    assert not webui.valid_setting("ROAM_DAILY_REPLY_LIMIT", 13)


def test_xss_and_defaults():
    defaults = TiebaConfig({})
    for key, value in zip(("ENABLE_ROAM", "ROAM_MAX_ACTIVE_BARS", "ROAM_DAILY_REPLY_LIMIT",
                           "ROAM_DAILY_LIKE_LIMIT", "ROAM_BLOCKED_BARS"), (False, 6, 12, 15, [])):
        assert defaults[key] == webui.SCHEMA[key]["default"] == value
    code = (Path(__file__).parents[1] / "views/media_surf/app.js").read_text("utf8")
    assert "ENABLE_ROAM: false," in code
    js = ""
    for name in ("esc", "num", "normalizeBarName", "safeUrl", "publicLink", "copyLinkButton", "roamRow"):
        start = code.index("  function " + name + "(")
        js += code[start:code.index("\n  }", start) + 4] + "\n"
    js += 'console.log(roamRow({bar_name: "\\"><img onerror=x>",reason:"<script>", state:"lurk"}))'
    node = shutil.which("node")
    result = subprocess.run([str(node), "-e", js], capture_output=True, check=True, timeout=8)
    assert b"<script>" not in result.stdout and b"<img" not in result.stdout and b"&quot;&gt;" in result.stdout


async def test_public_multiple_pages_and_drift(dive, monkeypatch):
    from astrbot_plugin_media_surf.media.tieba_dive.wire import Message
    monkeypatch.setattr(tieba, "anonymous_session", lambda: object())
    client = tieba.TiebaClient("", {})
    def page(index, count, *, has_more=None):
        more = int(index == 1) if has_more is None else int(has_more)
        meta = Message(field(3, index) + field(4, count) + field(5, 2) + field(6, more))
        return [{"pid": str(index), "floor": index}], meta, "8"
    for p2, ok in [(page(3, 2), False), (page(2, 2, has_more=True), False), (page(2, 3), True), (page(2, 2), True)]:
        client._page = AsyncMock(side_effect=[page(1, 2), p2])
        assert (await client.public_posts("8", rules=True))[1] is ok
        assert all(call.kwargs["session"] for call in client._page.await_args_list)


async def test_one_extra_bar_after_residents_and_no_side_effects(dive):
    mature(dive)
    dive.identify = AsyncMock(return_value=True)
    dive.unread_threads = AsyncMock(return_value=[])
    dive.process_items = AsyncMock(return_value=(3, 1))
    jobs.decide.side_effect = [GOOD, verdict()]
    result = await dive.run_round(read_bars=True, manual=True, poll_notices=False)
    dive.unread_threads.assert_awaited_once_with("常驻")
    dive.client.public_forum.assert_awaited_once_with(BAR)
    assert result["threads_read"] == 4 and result["replied"] == 2
    assert dive.store.recall_entries(time.time(), query="银河", include_shares=True)
    assert not dive.store.recall_entries(time.time(), query="银河", include_shares=False)
    dive.client.public_forum.side_effect = TimeoutError()
    second = await dive.run_round(read_bars=True, manual=True, poll_notices=False)
    assert second["threads_read"] == 3 and second["replied"] == 1
    assert dive.store.roam_bars()[0]["state"] == "mingle"


async def test_incomplete_rule_never_uses_cached_text(dive):
    mature(dive)
    dive.store.save_bar_rules(BAR, "允许发言", "1", time.time())
    dive.client.public_posts.side_effect = lambda tid, **kw: (posts(tid), tid != "1")
    await dive.roam_round(manual=True)
    dive.client.reply.assert_not_called()
    dive.client.agree.assert_not_called()
    assert not jobs.decide.called or "允许发言" not in str(jobs.decide.call_args)


async def test_ambiguous_like_and_missing_confidence(dive):
    mature(dive)
    jobs.decide.side_effect = [GOOD, {"like": True, "choice": "skip", "probabilities": {"like": 0}}]
    await dive.roam_round(manual=True)
    dive.client.agree.assert_not_called()
    dive.client.reply.assert_not_called()


def test_existing_database_upgrade(tmp_path):
    import sqlite3
    db = sqlite3.connect(tmp_path / "tieba_dive.sqlite3")
    db.executescript("CREATE TABLE digests(id INTEGER PRIMARY KEY, ts REAL NOT NULL, text TEXT NOT NULL);"
                     "INSERT INTO digests VALUES (1, 1, '原始见闻');")
    db.close()
    for _ in range(2):
        with Store(tmp_path, {}) as store:
            assert not store.roam_bars()
            assert store.search_digests_semantic("原始见闻", [], resident_reply=True)[0]["id"] == 1


async def test_config_ban_and_mixed_case(dive, monkeypatch):
    dive.config["ROAM_BLOCKED_BARS"] = ["相机吧", "GaMe"]
    monkeypatch.setattr(roam, "discover", AsyncMock())
    await dive.roam_round(manual=True)
    dive.client.public_forum.assert_not_called()
    assert not roam.allowed("game", dive.roam_excluded(), ())
    assert not roam.allowed("AbCd", set(), ("abcd",))


@pytest.mark.parametrize("text", ["你是 ＡＩ 吧", "这是机器人吗", "一眼 AI", "你是 AI 吗"])
async def test_teasing_is_ignored(dive, text):
    mature(dive)
    dive.client.notifications.return_value = [dict(kind="replyme", bar=BAR, text=text, uid="other",
                                                   tid="5", pid="7", timestamp=time.time())]
    assert await dive.due_notices(manual=True) == []
    assert dive.store.roam_bars()[0]["state"] == "lurk"
    dive.client.reply.assert_not_called()


async def test_two_distinct_visits_share_round_limit(dive):
    dive.config["ROAM_MAX_ACTIVE_BARS"] = 6
    dive.store.seed_roam([("相机", "park"), ("星空", "park")])
    dive._visit_roam = AsyncMock(return_value=True)
    await dive.roam_round(manual=True)
    calls = dive._visit_roam.await_args_list
    assert len(calls) == len({c.args[0] for c in calls}) == 2
    assert [c.args[3] for c in calls] == [0, 1]


def test_visible_reply_breaks_deletion_streak(dive):
    store = dive.store
    now = time.time()
    for i, visible in enumerate((False, True, False)):
        tid = str(30 + i)
        store.reconcile_roam(now - DAY, 3, set())
        store.observe_roam(BAR, INFO, now - DAY, 3, verified=True)
        assert store.observe_roam(BAR, INFO, now, 3, verified=True) == "mingle"
        store.mark_roam_read(tid, now, BAR)
        assert reserve(store, BAR, tid, now)
        store.finish_reply("roam:" + tid, "sent", "hello", "10", due=now + 600)
        store.verify("roam:" + tid, visible, now + 43200, checked_at=now + 600)
        row = store.roam_bars()[0]
        assert row["delete_count"] == int(not visible)
        assert row["state"] == ("mingle" if visible else "cooldown")
        now += 9 * DAY


async def test_rejected_once_with_safe_message(dive, caplog):
    mature(dive)
    jobs.decide.side_effect = [GOOD, verdict(like=False)]
    payload = {"error": {"errno": 271, "error_msg": "内容未获通过 私聊词\n" + "文" * 160}}
    with pytest.raises(tieba.ApiError) as caught:
        tieba._json_data(json.dumps(payload).encode())
    dive.client.reply.side_effect = caught.value
    await dive.roam_round(manual=True)
    dive.client.reply.assert_awaited_once()
    row = dive.store.action_page(1, 0)[0]
    assert row["status"] == "rejected"
    detail = row["error_detail"]
    assert detail.startswith("ApiError code=271") and detail in caplog.text
    assert "私聊词" not in detail and "\n" not in detail and len(detail) <= 120
    assert not dive.store.due(time.time() + 610)
