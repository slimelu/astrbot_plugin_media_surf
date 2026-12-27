"""Offline regression tests. No dashboard, remote accounts or live data required."""

import base64
import json
import logging
import os
import shutil
import socket
import stat
import subprocess
import sys
import tempfile
import time
import unittest
from contextlib import contextmanager
from datetime import date
from importlib.util import find_spec
from ipaddress import ip_address
from pathlib import Path
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, MagicMock, Mock, patch
from urllib.parse import urlencode

ROOT = Path(__file__).resolve().parents[1]
if __name__ == "__main__":
    sys.path.insert(0, str(ROOT.parent))


@contextmanager
def _host_imports():
    if "astrbot" in sys.modules or find_spec("astrbot") is not None:
        yield
        return
    logger = logging.getLogger("offline")
    stubs = {
        "astrbot": NS(logger=logger), "astrbot.api": NS(logger=logger),
        "astrbot.api.web": NS(request=None, json_response=None, error_response=None),
        "astrbot.core.exceptions": NS(EmptyModelOutputError=ValueError),
        "astrbot.core.provider.register": NS(llm_tools=None),
        "astrbot.core.utils.astrbot_path": NS(get_astrbot_config_path=None, get_astrbot_temp_path=None,
                                               get_astrbot_data_path=None),
    }
    sys.modules.update(stubs)
    try:
        yield
    finally:
        for name in stubs:
            sys.modules.pop(name, None)


with _host_imports():
    from astrbot_plugin_media_surf import webui
    from astrbot_plugin_media_surf.media import activity, hot_topics
    from astrbot_plugin_media_surf.media.auth import qrlogin
    from astrbot_plugin_media_surf.media.bili_surf import api, inbox
    from astrbot_plugin_media_surf.media.tieba_dive.webui import WebUI as TiebaUI
    from astrbot_plugin_media_surf.media.tools import owner_attachment as attachments
    from astrbot_plugin_media_surf.media.transcription import bcut_provider as bcut


BLOG = "https://example.com/blog/oauth-token-auth-guide"
PUBLIC = [
    BLOG, "https://example.com/blog/jwt-token-auth", "https://github.com/org/secret-manager",
    "https://example.com/key?topic=token&author=abc#authentication",
    "https://example.com/guide?topic=blog/token", "https://example.com/blog/100%25-auth",
    "https://example.com/blog/bearer%20token%20guide",
    "https://www.douyin.com/video/1234567890123456789",
    "https://tieba.baidu.com/p/1234567890123456789?tid=1234567890123456789",
]
FIELDS = ("token", "sig", "auth", "key", "secret", "signature", "cookie", "access_token", "apiKey")
SAMPLE_SEGMENTS = ".".join((base64.urlsafe_b64encode(b'{"demo":true}').decode().rstrip("="), "sample", "note"))
PRIVATE = [BLOG + sep + urlencode({key: "abc"}) for key in FIELDS for sep in ("?", "#", "#page?")]
PRIVATE += ["ftp://example.com/blog", BLOG + "?page=1&to%6Ben=abc", BLOG + "#access%255Ftoken=abc",
            BLOG + "?data=" + SAMPLE_SEGMENTS]


class PublicLinks(unittest.TestCase):
    def test_public_paths_and_private_parameters(self):
        for link in PUBLIC:
            self.assertEqual(webui._public_url(link), link)
        for link in PRIVATE:
            self.assertFalse(webui._public_url(link))
        self.assertFalse(webui._public_url(BLOG, ("guide",)))

    def test_browser_links_match_python(self):
        node = shutil.which("node")
        if not node or not Path(node).is_file():
            self.skipTest("Node unavailable")
        source = (ROOT / "views/media_surf/app.js").read_text(encoding="utf8")
        helpers = (source[source.index("  function safeUrl("):source.index("  function rasterImage(")]
                   + source[source.index("  function visiblePlatforms("):source.index("  function savedItem(")])
        checks = """
const docs = {key: "enable_owner_documents"};
const rows = [{...docs, enabled: false}, docs, {...docs, enabled: true}, {key:"web", enabled:false}];
console.log(JSON.stringify([JSON.parse(process.argv[1]).map(publicLink), visiblePlatforms(rows)]));
"""
        result = subprocess.run(
            [str(node), "-e", helpers + checks, json.dumps(PUBLIC + PRIVATE)],
            capture_output=True, check=True, text=True, timeout=10,
        )
        links, rows = json.loads(result.stdout)
        self.assertEqual(links, PUBLIC + [""] * len(PRIVATE))
        self.assertEqual(rows, [{"key": "enable_owner_documents", "enabled": True}, {"key": "web", "enabled": False}])


class Brief(unittest.IsolatedAsyncioTestCase):
    async def test_only_detail_fetch_uses_original_link(self):
        with tempfile.TemporaryDirectory() as root:
            gate = NS(preview=AsyncMock(return_value=("private", [])), send=AsyncMock(return_value=False))
            service = hot_topics.HotTopics(NS(), gate, root, lambda: "",
                                           settings={"enabled": True, "share_enabled": True})
            day = date.today().isoformat()
            public = BLOG + "?id=1234567890123456789"
            raw = public + "&" + urlencode(dict.fromkeys(FIELDS, "abc"))
            feed = [{"title": "文章", "url": raw, "source": "博客", "summary": "摘要", "rss": True}]
            candidates, items = service._prepare(day, [feed], [])
            added = service._store(day, "morning", hot_topics._fallback(candidates), {}, time.time(), items)
            archive = service.get_brief_day(day)
            self.assertEqual(archive["items"][0]["url"], public)
            self.assertEqual(archive["sections"][0]["items"][0]["url"], public)
            service._window = lambda: "morning"
            first_key = next(iter(added))
            added[first_key]["score"] = 9
            with patch.object(hot_topics, "article_text", AsyncMock(return_value="正文")) as fetch, \
                    patch.object(hot_topics, "_hot_chat", AsyncMock(return_value="分享内容")):
                await service._share("morning", [], added, {"candidate_id": first_key}, [])
                detail = json.loads(await service.tool(1))
            self.assertEqual([call.args[0] for call in fetch.await_args_list], [raw, raw])
            self.assertEqual(gate.preview.await_args.kwargs["url"], public)
            self.assertEqual(gate.send.await_args.args[2], public)
            self.assertEqual(detail["url"], public)
            self.assertEqual(detail["text"], "正文")


class PrivateMessages(unittest.IsolatedAsyncioTestCase):
    def test_assignments_do_not_hide_normal_discussion(self):
        normal = "在学 OAuth 和 JWT，API key 是什么？"
        self.assertEqual(inbox._safe_incoming(normal, True), "在学 OAuth 和 JWT,API key 是什么?")
        self.assertEqual(inbox._safe_incoming("讨论 Bearer token 的用法", True), "讨论 Bearer token 的用法")
        self.assertEqual(inbox._safe_incoming('A & "B" <item> \'C\'', True), 'A & "B" <item> \'C\'')
        self.assertEqual(inbox._safe_incoming("笔记 " + SAMPLE_SEGMENTS, True), "笔记 ***")
        for label in ("Bearer ", "JWT: ", "API Key = ", "Cookie: ", "token=", "access_token: "):
            with self.subTest(label=label):
                clean = inbox._safe_incoming("学习笔记 " + label + "sample", False)
                self.assertIn("学习笔记", clean)
                self.assertNotIn("sample", clean)

    def test_dashboard_masks_previously_saved_previews(self):
        surf = NS(db=NS(), _account_hash=lambda: "", settings={"pm_daily_limit": 1},
                  inbox=lambda: [{"preview": "笔记 token=abc", "reply_text": "回复 JWT: sample"}])
        ui = webui.WebUI(NS(surf=surf, _services=NS()))
        row = ui._read_verify_pm()["pms"][0]
        self.assertIn("笔记", row["incoming"])
        self.assertIn("回复", row["reply"])
        self.assertNotRegex(str(row), r"abc|sample")

    async def test_prompt_recall_preview_and_ledger_are_clean(self):
        def pm(seq, content):
            return dict(sender_uid=2, msg_seqno=seq, msg_type=1, timestamp=time.time(),
                        content=json.dumps({"content": content}))

        async def safe_read(call, default):
            return await call

        async def record(*args, **kwargs):
            saved.append(kwargs["ledger"])
            return True

        saved, stored = [], {}
        rows = [pm(3, "今天学到 token=abc 和 API Key: example"), pm(2, "昨日笔记 Bearer sample"),
                pm(1, "前天笔记 Cookie: demo")]
        surf = NS(services=NS(cookies=NS(get=lambda: {"DedeUserID": 1})), _account_hash=lambda: "local",
                  inbox_baseline=lambda _: 0, day_start=lambda: 0, safe_read=safe_read,
                  settings=dict(enabled=True, pm_enabled=True, pm_block_links=True, blocked_uids=[],
                                pm_peer_daily_limit=2, pm_daily_limit=2),
                  db=NS(action_count=lambda *_: 0, action_exists=lambda _: False, add_action=Mock(), set=stored.__setitem__),
                  api=NS(read=AsyncMock(side_effect=[{"session_list": [{"talker_id": 2}]}, {"messages": rows}])),
                  recall=Mock(return_value=[]), ask=AsyncMock(return_value="这篇笔记很有意思"), write_action=record)
        with patch.object(inbox, "_worth_reply", AsyncMock(return_value=True)):
            await inbox.poll_private(surf)
        prompt = surf.ask.await_args.args[0]
        self.assertIn("昨日笔记", prompt)
        self.assertIn("前天笔记", prompt)
        for item in (prompt, surf.recall.call_args.kwargs["query"], stored["inbox"][0]["preview"], saved[0]["preview"]):
            self.assertIn("今天学到", item)
            self.assertNotRegex(item, r"abc|example|sample|demo")


def _response(body, *, status=200, oversized=None):
    raw = body.encode("utf8") if isinstance(body, str) else json.dumps(body).encode("utf8")
    response = MagicMock(status=status, cookies={}, content_length=8 * 1024**2 if oversized == "header" else None)
    response.__aenter__.return_value = response
    response.text = AsyncMock(return_value=raw.decode("utf8"))
    response.json = AsyncMock(return_value=body)

    async def chunks(size):
        if oversized == "stream":
            for _ in range(128):
                yield b" " * 65536
        yield raw[:1]
        yield raw[1:]

    response.content.iter_chunked.side_effect = chunks
    return response


class ResponseLimits(unittest.IsolatedAsyncioTestCase):
    async def test_surf_limits_preserve_text_and_business_codes(self):
        transport = api.BiliAPI(NS(cookies=NS(get=dict), bili_guest=NS()))

        async def read(body, *, as_text=False, **options):
            transport.session = NS(request=lambda *a, **kw: _response(body, **options))
            return await transport.request("GET", api.API, cookies={}, as_text=as_text)

        for text, body in ((False, {"code": 0}), (True, "正文")):
            self.assertEqual(await read(body, as_text=text), (body, {}))
            for kind in ("header", "stream"):
                with self.subTest(text=text, kind=kind), self.assertRaises(api.APIError):
                    await read(body, as_text=text, oversized=kind)
        with self.assertRaises(api.APIError) as caught:
            await read({"code": -101}, status=403)
        self.assertEqual((caught.exception.code, caught.exception.http_status), (-101, 403))

    async def test_generation_and_polling_bound_both_header_and_stream(self):
        service = qrlogin.QRLoginService()
        with patch.object(qrlogin.aiohttp, "ClientSession") as factory:
            session = factory.return_value.__aenter__.return_value
            session.get = Mock()
            for kind in (None, "header", "stream"):
                session.get.return_value = _response(
                    {"code": 0, "data": {"url": BLOG, "qrcode_key": "sample"}}, oversized=kind)
                with self.subTest(kind=kind, action="generate"):
                    self.assertEqual(bool(await service.generate()), kind is None)
                session.get.return_value = _response({"code": 0, "data": {"code": 86101}}, oversized=kind)
                with self.subTest(kind=kind, action="poll"):
                    expected = qrlogin.LoginStatus.ERROR if kind else qrlogin.LoginStatus.WAITING
                    self.assertEqual((await service.poll("sample")).status, expected)


class Dashboard(unittest.IsolatedAsyncioTestCase):
    async def test_all_routes_enforce_the_host_identity_before_dispatch(self):
        registered = []
        context = NS(registered_web_apis=registered, register_web_api=lambda *entry: registered.append(entry))
        plugin = NS(context=context, tieba_dive=NS(webui=TiebaUI(NS())), clear_rewatch=AsyncMock())
        foreground = AsyncMock(return_value=NS(status_code=200))
        ui = webui.WebUI(plugin, foreground=foreground)
        ui.register()
        self.assertEqual(len(registered), 69)
        self.assertEqual({method for path, method, _ in ui.routes if path == "tieba/roam"}, {"GET", "POST"})
        with patch.object(webui, "error_response", lambda message, status_code: NS(status_code=status_code)), \
                patch.object(webui, "request", NS()) as request:
            for username, scope, status in (("", None, 401), ("admin", "other", 403), ("admin", webui.PLUGIN, 200)):
                request.username, request.plugin_name = username, scope
                observed = [(await handler()).status_code for _, handler, *_ in registered]
                self.assertEqual(observed, [status] * len(registered))
            self.assertEqual(foreground.await_count, len(registered))
            stale = registered[0][1]
            ui.unregister()
            self.assertEqual(registered, [])
            self.assertEqual((await stale()).status_code, 503)

    async def test_untracked_handlers_also_require_login(self):
        plugin = NS(clear_rewatch=AsyncMock())
        ui = webui.WebUI(plugin)
        clear = next(fn for path, _, fn in ui.routes if path == "cache/clear")
        with patch.object(webui, "request", NS()) as request, \
                patch.object(webui, "error_response", lambda message, status_code: status_code), \
                patch.object(webui, "_ok", lambda data: data):
            self.assertEqual(await clear(), 401)
            self.assertEqual(await ui.cache_clear(), 401)
            plugin.clear_rewatch.assert_not_awaited()
            request.username = "admin"
            self.assertEqual(await clear(), {"cleared": True})
            plugin.clear_rewatch.assert_awaited_once()

    def test_owner_documents_require_an_enabled_setting(self):
        key = "enable_owner_documents"
        services = NS(config=NS())
        ui = webui.WebUI(NS(_services=services, surf=NS(settings={"enabled": False})))
        with patch.object(webui, "llm_tools", NS(get_func=lambda name: None)):
            self.assertFalse(ui._media_values()[key])
            for enabled in (False, True):
                services.config = webui.PluginConfig(enable_owner_documents=enabled)
                rows = ui._platforms(ui._media_values())
                self.assertEqual([row["enabled"] for row in rows if row["key"] == key], [True] if enabled else [])


class Attachments(unittest.TestCase):
    def test_startup_removes_only_expired_owned_files(self):
        with tempfile.TemporaryDirectory() as root:
            directory = Path(root).resolve() / attachments.INBOX
            directory.mkdir()
            fresh = directory / ("c" * 32 + ".md")
            unrelated = directory / "notes.txt"
            fresh.write_bytes(b"sample")
            for path in (unrelated, directory / ("a" * 32 + ".pdf"), directory / ("b" * 32 + ".part")):
                path.write_bytes(b"sample")
                old = time.time() - 901
                os.utime(path, (old, old))
            plugin = NS(context=NS(), _owner_document_ingress=None,
                        _services=NS(data_dir=str(directory.parent / webui.PLUGIN),
                                     config=webui.PluginConfig(enable_owner_documents=False)))
            with patch.object(attachments, "Timer") as timer:
                webui.WebUI(plugin).register()
            self.assertEqual(set(directory.iterdir()), {fresh, unrelated})
            if os.name != "nt":
                self.assertEqual(stat.S_IMODE(fresh.stat().st_mode), 0o600)
            timer.return_value.start.assert_called_once()
            delay, callback = timer.call_args.args
            self.assertTrue(890 <= delay <= 901)
            os.utime(fresh, (old, old))
            callback(*timer.call_args.kwargs["args"])
            self.assertEqual(list(directory.iterdir()), [unrelated])

    def test_new_attachment_expires_without_another_upload(self):
        with tempfile.TemporaryDirectory() as root:
            document = Path(root).resolve() / "sample.txt"
            document.write_bytes(b"sample")
            directory = document.parent / attachments.INBOX
            with patch.object(attachments, "TTL", 0.15):
                target = directory / attachments.stash(directory, document)
                self.assertEqual(target.read_bytes(), b"sample")
                if os.name != "nt":
                    self.assertEqual(stat.S_IMODE(directory.stat().st_mode), 0o700)
                    self.assertEqual(stat.S_IMODE(target.stat().st_mode), 0o600)
                deadline = time.monotonic() + 2
                while target.exists() and time.monotonic() < deadline:
                    time.sleep(0.02)
                self.assertFalse(target.exists())
                self.assertEqual(document.read_bytes(), b"sample")


class Uploads(unittest.TestCase):
    origin = "https://boss.hdslb.com/audio?part=1"

    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.audio = Path(temp.name) / "audio.mp3"
        self.audio.write_bytes(b"sample")
        self.session = bcut.requests.Session()
        self.session.trust_env = False
        self.addCleanup(self.session.close)
        self.session.put = Mock(return_value=NS(status_code=200, headers={}, raise_for_status=lambda: None))
        self.transcriber = bcut.BCutTranscriber()

    def upload(self, url, addresses):
        info = dict(upload_urls=[url], per_size=6, in_boss_key="", resource_id=1, upload_id=1)
        self.transcriber._post_json = Mock(side_effect=[info, {"done": True}])
        records = [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (str(ip_address(ip)), 443)) for ip in addresses]
        with patch.object(socket, "getaddrinfo", return_value=records):
            return self.transcriber._upload(self.session, self.audio)

    def test_only_trusted_https_public_addresses_can_receive_audio(self):
        private = ip_address("10.0.0.1")
        for url, addresses in ((BLOG, ["1.1.1.1"]), (self.origin.replace("https:", "http:"), ["1.1.1.1"]),
                               (self.origin, []), (self.origin, [private]), (self.origin, ["1.1.1.1", private])):
            with self.subTest(url=url, records=len(addresses)), self.assertRaises(bcut.TranscriptionError):
                self.upload(url, addresses)
        self.session.put.assert_not_called()

    def test_redirect_is_not_followed_or_committed(self):
        self.session.put.return_value.status_code = 307
        with self.assertRaises(bcut.TranscriptionError):
            self.upload(self.origin, ["1.1.1.1"])
        self.assertIs(self.session.put.call_args.kwargs.get("allow_redirects"), False)
        self.assertEqual(self.transcriber._post_json.call_count, 1)

    def test_public_upload_keeps_signed_query_and_host(self):
        self.assertEqual(self.upload(self.origin, ["1.1.1.1"]), {"done": True})
        url, options = self.session.put.call_args.args[0], self.session.put.call_args.kwargs
        self.assertEqual(url, "https://1.1.1.1/audio?part=1")
        self.assertEqual(options["headers"]["Host"], "boss.hdslb.com")
        self.assertEqual(options["data"], b"sample")
        self.assertIs(options["allow_redirects"], False)
        tls = self.session.get_adapter(url).poolmanager.connection_pool_kw
        self.assertEqual(tls["server_hostname"], "boss.hdslb.com")
        self.assertEqual(tls["assert_hostname"], "boss.hdslb.com")


class Activity(unittest.TestCase):
    def test_snapshot_never_reuses_an_unrelated_temp_file(self):
        with tempfile.TemporaryDirectory() as root:
            tracker = activity.MediaActivity(root)
            other = tracker.path.with_suffix(".tmp")
            other.write_text("留存", encoding="utf8")
            rows = [{"summary": "文章"}]
            tracker._save(rows)
            self.assertEqual(json.loads(tracker.path.read_bytes()), rows)
            self.assertTrue(other.exists())
            self.assertEqual(other.read_text(encoding="utf8"), "留存")
            self.assertEqual(set(Path(root).iterdir()), {other, tracker.path})


if __name__ == "__main__":
    unittest.main()
