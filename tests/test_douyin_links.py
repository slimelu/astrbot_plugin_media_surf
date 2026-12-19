import json
from datetime import datetime, timedelta
from pathlib import Path
import shutil
import subprocess
from types import SimpleNamespace as NS

from aiohttp import web
from aiohttp.test_utils import TestServer
import pytest

from astrbot_plugin_media_surf import webui
from astrbot_plugin_media_surf.media import hot_topics
from astrbot_plugin_media_surf.media.daily_brief_web import _health_snapshot
from astrbot_plugin_media_surf.media.douyin_surf import client, service


def reader(tmp_path, **opts):
    settings = dict(sleep_start="23:00", sleep_end="08:30", min_gap_minutes=240)
    return service.DouyinSurf(NS(_raw_config={"douyin_surf": dict(enabled=True, **opts)},
                                 surf=NS(settings=settings), _services=NS(data_dir=tmp_path),
                                 _terminating=False))


def test_independent_rounds(tmp_path):
    dy = reader(tmp_path)
    assert (dy.rounds, dy.limit, dy.min_gap_minutes) == (2, 3, 150)
    opts = dict(rounds_per_day=4, per_round_limit=4, min_gap_minutes=150)
    dy._configure(webui._workbench_patch({"douyin_surf": opts})["douyin_surf"])
    for day in range(14):
        now = datetime(2026, 12, 17) + timedelta(days=day)
        slots = service.schedule_times(now, dy.schedule_settings())
        assert len(slots) == 4 and len(slots) * dy.limit == 16
        assert all("08:30" <= t.strftime("%H:%M") < "23:00" for t in slots)
        assert all(b - a >= timedelta(minutes=150) for a, b in zip(slots, slots[1:]))
    assert dy.bili.settings["min_gap_minutes"] == 240
    for key, high in (("rounds_per_day", 6), ("per_round_limit", 8), ("min_gap_minutes", 720)):
        webui._workbench_patch({"douyin_surf": {key: high}})
        with pytest.raises(ValueError):
            webui._workbench_patch({"douyin_surf": {key: high + 1}})
    with pytest.raises(ValueError):
        webui._workbench_patch({"douyin_surf": {"min_gap_minutes": 29}})


@pytest.mark.parametrize("code,body,error", [
    (200, b'{"status_code":0,"data":{"word_list":[]}}', "empty_word_list"),
    (200, b'{"status_code":0,"data":{"word_list":[{"word":"example"}]}}', ""),
    (200, b"invalid", "parse_error"), (403, b"", "http_403"),
    (503, b"", "http_503"), (0, b"", "timeout"),
])
async def test_hot_health_and_cache(tmp_path, monkeypatch, code, body, error):
    display = {"": "", "empty_word_list": "抓取为空", "parse_error": "解析失败",
               "http_403": "HTTP 4xx", "http_503": "HTTP 5xx", "timeout": "连接超时"}
    calls = []

    async def reply(request):
        calls.append(1)
        return web.Response(status=code, body=body)

    app = web.Application()
    app.router.add_get("/", reply)
    async with TestServer(app) as server:
        monkeypatch.setattr(client, "request_parts", lambda *_: (str(server.make_url("/")), {}, None))
        if not code:
            async def timeout(*args, **kwargs):
                calls.append(1)
                raise TimeoutError("private detail")
            monkeypatch.setattr(client.aiohttp.ClientSession, "_request", timeout)
        monkeypatch.setattr(hot_topics, "FEEDS", {})
        dy = reader(tmp_path)
        dy.session, dy.generation = ({}, "test", float("inf")), 0
        brief = hot_topics.HotTopics(None, None, tmp_path, None, settings={"rss_feeds": []})
        brief.douyin_feed = dy.hot
        for _ in range(2):
            _, health = await brief._gather()
            row = health["douyin"]
            assert (row["http_status"], row["error"]) == (code, error)
            assert row["item_count"] == int(not error)
            view = webui._health(_health_snapshot([(1, json.dumps(health))]), ())[0]
            assert (view["http_status"], view["error"]) == (code, display[error])
        assert len(calls) == 1
        assert dy.hot_cache[0] - service.time.monotonic() == pytest.approx(300 if error else 3600, abs=5)
        dy.hot_cache = (0, [])
        await dy.hot()
        assert len(calls) == (1 if code == 403 else 2)



def test_copy_links():
    root = Path(__file__).resolve().parents[1]
    js = (root / "views/media_surf/app.js").read_text("utf8")
    assert js.count("</a>") == js.count("</a>${copyLinkButton(")
    assert 'closest("[data-copy-url]")' in js and "onclick=" not in js.lower()
    helpers = ""
    for name in ("esc", "safeUrl", "publicLink", "copyLinkButton", "copyLink"):
        start = js.index("  " + ("async " if name == "copyLink" else "") + "function " + name + "(")
        helpers += js[start:js.index("\n  }", start) + 4] + "\n"
    checks = r"""
const assert = require("node:assert/strict");
const url = "https://example.org/?x=1&y=2";
for (const bad of ["javascript:alert(1)", "data:text/html,x", "//example.org", 'https://x/" onclick="x',
                   "https://example.org/?token=bad", "https://user@example.org/"]) assert.equal(copyLinkButton(bad), "");
assert(copyLinkButton(url).includes("x=1&amp;y=2"));
let selected, removed, blur, written;
const field = {focus(){}, select(){selected=true}, remove(){removed=true}, setAttribute(){},
               addEventListener(_,fn){blur=fn}};
const document = {createElement:()=>field, execCommand:()=>true};
const navigator = {clipboard:{writeText:async value=>{written=value}}};
const button = {dataset:{copyUrl:url}, after(){}, focus(){}};
const setTimeout = ()=>{};
(async()=>{
 await copyLink(button);
 assert.equal(written,url); assert.equal(button.textContent,"已复制");
 navigator.clipboard.writeText=async()=>{throw Error()};
 await copyLink(button);
 assert(selected && removed && field.readOnly && field.value===url);
 removed=selected=false;
 document.execCommand=()=>false;
 await copyLink(button);
 assert(selected && !removed); assert.equal(button.textContent,"请手动复制");
 blur(); assert(removed);
})().catch(()=>process.exit(1));
"""
    node = shutil.which("node")
    if not node:
        pytest.skip("Node.js required for clipboard tests")
    subprocess.run([str(node), "-e", helpers + checks], check=True, timeout=8)


async def test_signed_request_preserves_query_and_detects_logout(monkeypatch, caplog):
    seen = []

    async def reply(request):
        seen.append((request.raw_path, request.cookies.get("sessionid"), await request.text()))
        response = web.json_response({"status_code": 0})
        response.headers.add("Set-Cookie", "other=ok")
        response.headers.add("Set-Cookie", "sessionid=; Max-Age=0")
        return response

    app = web.Application()
    app.router.add_post("/", reply)
    server = TestServer(app)
    await server.start_server(access_log=None)
    try:
        query = "/?a_bogus=fake%2Bsig%2F%3D"
        url = str(server.make_url("/")).rstrip("/") + query
        monkeypatch.setattr(client, "request_parts", lambda *_: (url, {}, "key=value"))
        caplog.set_level("DEBUG")
        with pytest.raises(client.Stop, match="logout"):
            await client.fetch("feed", {"sessionid": "fake-session"}, "test")
        assert seen == [(query, "fake-session", "key=value")]
        assert "fake-session" not in caplog.text and "a_bogus" not in caplog.text
    finally:
        await server.close()
