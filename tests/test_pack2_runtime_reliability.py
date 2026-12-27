"""Offline runtime regressions. Also runnable directly without a running AstrBot host."""

import asyncio
import importlib.util
import json
import logging
import sqlite3
import sys
import tempfile
import threading
import unittest
from contextlib import closing
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

if __name__ == "__main__":
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
    if importlib.util.find_spec("astrbot") is None:
        # Standalone interpreter only. Never install substitutes in a host test suite.
        sys.modules["astrbot"] = sys.modules["astrbot.api"] = SimpleNamespace(
            logger=logging.getLogger("offline"),
        )
        sys.modules["astrbot.core.exceptions"] = SimpleNamespace(EmptyModelOutputError=RuntimeError)
        sys.modules["astrbot.core.utils.astrbot_path"] = SimpleNamespace(
            get_astrbot_config_path=tempfile.gettempdir, get_astrbot_data_path=tempfile.gettempdir,
        )

from astrbot_plugin_media_surf.media import bilibili_evidence as bili
from astrbot_plugin_media_surf.media import discussion, video_routes, xhs_media
from astrbot_plugin_media_surf.media.bili_surf import store as bili_store
from astrbot_plugin_media_surf.media.core import share_gate
from astrbot_plugin_media_surf.media.core.types import VideoInfo
from astrbot_plugin_media_surf.media.douyin_surf import client, service
from astrbot_plugin_media_surf.media.tieba_dive.store import Store

BVID = "BV1xx411c7mD"


class NoFTS(sqlite3.Connection):
    """Emulate an SQLite build without FTS5, retaining real transactions and LIKE."""

    def execute(self, sql, *args):
        if "using fts5" in sql.lower():
            raise sqlite3.OperationalError("no such module: fts5")
        return super().execute(sql, *args)

    def executescript(self, sql):
        if "using fts5" in sql.lower():
            raise sqlite3.OperationalError("no such module: fts5")
        return super().executescript(sql)


class RuntimeReliability(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()

    def test_without_fts_can_write_update_recall_and_page(self):
        def connect(path, *, shared):
            db = sqlite3.connect(path, factory=NoFTS, check_same_thread=not shared)
            db.row_factory = sqlite3.Row
            return db

        with patch.object(bili_store, "connect", connect), bili_store.SurfStore(self.root) as db:
            record = dict(bvid=BVID, title="初稿", tags=["天文"], author="Alice", score=9,
                          objective_fact="发现星云", evidence_level="visual_only")
            self.assertTrue(db.record_watch(record))
            self.assertTrue(db.record_watch(dict(record, title="观察日记", page=2, watched_at=2)))
            db.record_watch(dict(record, title="终稿", watched_at=1))
            self.assertEqual(db.recall("初稿"), [])
            self.assertEqual([r["page"] for r in db.recall("星云 alice 天文", offset=1)], [1])
            rows, total, _, _ = db.watch_page("观察", "visual_only", 8, "", 10, 0)
            self.assertEqual((total, [r["page"] for r in rows]), (1, [2]))
            self.assertTrue(db.seen(BVID, 2))
            self.assertEqual(db.recall("%%%"), [])
        # Switching back to an FTS-enabled image must not hide offline writes.
        with bili_store.SurfStore(self.root) as db:
            self.assertEqual([r["page"] for r in db.recall("终稿")], [1])
            db.record_watch(dict(record, title="修订版"))
            self.assertEqual(db.recall("终稿"), [])
            self.assertEqual(db.watch_page("修订版", "", None, "", 10, 0)[1], 1)

    def test_reload_does_not_requeue_an_active_claim(self):
        with bili_store.SurfStore(self.root) as replacement:
            with bili_store.SurfStore(self.root) as active:
                active.enqueue("task", "round", {}, 1)
                self.assertTrue(active.claim("task"))
                replacement.reset_running()
                self.assertFalse(replacement.claim("task"))
                self.assertTrue(active.running("task"))
                self.assertEqual(replacement.due(2), [])
            # The former owner exited without marking its job. It can now be recovered.
            self.assertEqual([row["key"] for row in replacement.due(2)], ["task"])
            self.assertTrue(replacement.claim("task"))
            replacement.reset_running()
            self.assertFalse(replacement.claim("task"))

    async def test_slow_asr_reaches_the_next_read_in_the_same_conversation(self):
        cache = video_routes.VideoCache()
        self.addAsyncCleanup(cache.shutdown)
        services = SimpleNamespace(config=SimpleNamespace(discussion_allow_audio_asr=True),
                                   video_cache=cache, http_client=None)
        reader = bili.BilibiliEvidence(SimpleNamespace(services=services, closed=False))
        self.addAsyncCleanup(reader.close)
        info = VideoInfo(BVID, "示例", duration=12, raw={"cid": 1})
        speech = asyncio.get_running_loop().create_future()

        async def analyze():
            result = dict(status="ready", route="native_video", visual_text="画面",
                          text="画面", transcript="")
            cache.defer_transcript(speech, result)
            return result

        async def read_media(*args, **kwargs):
            return await cache.evidence(BVID, analyze)

        reader._read_media = read_media
        reader._read_transcript = AsyncMock(return_value=("", "metadata_only", []))
        with (
            patch.object(bili, "get_video_info", AsyncMock(return_value=info)),
            patch.object(bili, "get_hot_comments", AsyncMock(return_value=[])),
            patch.object(bili, "_read_danmaku", AsyncMock(return_value=())),
        ):
            first = await reader.read_video(BVID, scope="room")
            self.assertEqual(first["basis"], "visual_only")
            speech.set_result("[00:01-00:08] 迟到的语音")
            await asyncio.sleep(0)
            second = await reader.read_video(BVID, scope="room")
            self.assertEqual((second["basis"], second["text"]), ("video_asr", "迟到的语音"))
            reader._read_media = AsyncMock(side_effect=AssertionError("completed evidence was not cached"))
            self.assertEqual((await reader.read_video(BVID))["evidence_level"], "visual+audio")

    async def test_xhs_slow_asr_owns_independent_input_and_download_is_erased(self):
        config = SimpleNamespace(discussion_allow_audio_asr=True, enable_video_visual_understanding=True)
        services = SimpleNamespace(data_dir=self.root, config=config, visual=SimpleNamespace(),
                                   video_cache=video_routes.VideoCache())
        self.addAsyncCleanup(services.video_cache.shutdown)
        pipeline = xhs_media.XhsMediaPipeline(services)
        self.addAsyncCleanup(pipeline.close)
        note = dict(note_id="demo", source_key="xiaohongshu:demo:video", public_video=True,
                    duration=12, media_url="https://media.xhscdn.com/example.mp4")
        pin = self.root / "input.mp4"
        paths = {}

        async def download(url, target):
            paths["source"] = target
            target.write_bytes(b"movie")

        async def read_local(media, *, load, source_key, **kwargs):
            async with load() as (local, probe, track):
                path = track[0] if track else local
                paths["worker"] = path
                video_routes._link_or_copy(path, pin)
                paths["same"] = pin.samefile(paths["source"])
                return dict(source_key=source_key, status="ready", visual_text="画面",
                            duration=probe[0], has_audio=True)

        services.visual.read_local = read_local
        pipeline._download = download
        with (
            patch.object(xhs_media, "find_ffmpeg", return_value=sys.executable),
            patch.object(xhs_media, "probe_local_video", AsyncMock(return_value=(12, True))),
            patch("astrbot_plugin_media_surf.media.xhs_ocr.read_screen_subtitles",
                  AsyncMock(return_value={"status": "unavailable"})),
        ):
            result = await pipeline.process(note)
        self.assertEqual(result["status"], "ready")
        self.assertFalse(paths["same"])
        self.assertFalse(paths["source"].parent.exists())
        self.assertFalse(paths["worker"].exists())
        self.assertEqual(pin.read_bytes(), b"movie")
        self.assertEqual(pin.stat().st_nlink, 1)

    async def test_tieba_busy_writer_does_not_hold_the_event_loop(self):
        with (
            Store(self.root, {}) as store,
            closing(sqlite3.connect(store.path, check_same_thread=False)) as db,
        ):
            db.execute("BEGIN IMMEDIATE")
            # Bound the original blocking behavior even when the loop cannot run its timers.
            watchdog = threading.Timer(1, db.rollback)
            watchdog.start()
            try:
                with Store(self.root, {}) as other:
                    self.assertEqual(other.state("baseline"), store.state("baseline"))
                self.assertFalse(store.claim("thread", "busy", 1))
                store.increment("read", 1)
                store.refund("read", 1)
                store.increment("read", 1)
                self.assertFalse(store.reserve_count("read", 1, 10))
                await asyncio.sleep(0)
                self.assertEqual(store.count("read", 1), 0)
                self.assertTrue(db.in_transaction)
            finally:
                watchdog.cancel()
                watchdog.join()
                db.rollback()
            self.assertFalse(store.has_claimed("thread", "busy"))
            self.assertTrue(await store.run_write(store.claim, "thread", "busy", 1))
            self.assertFalse(store.claim("thread", "busy", 1))
            self.assertEqual(store.count("read", 1), 1)

    async def test_async_claim_waits_off_loop_and_commits_only_once(self):
        with Store(self.root, {}) as store, closing(sqlite3.connect(store.path)) as db:
            loop = asyncio.get_running_loop()
            entered = asyncio.Event()

            def claim():
                loop.call_soon_threadsafe(entered.set)
                return store.claim("thread", "queued", 1)

            db.execute("BEGIN IMMEDIATE")
            first = asyncio.create_task(store.run_write(claim))
            try:
                await asyncio.wait_for(entered.wait(), 1)
                self.assertFalse(first.done())
                self.assertFalse(store.has_claimed("thread", "queued"))
            finally:
                db.rollback()
            self.assertTrue(await first)
            self.assertFalse(await store.run_write(claim))
            self.assertTrue(store.has_claimed("thread", "queued", now=1))

    def test_douyin_descriptions_are_not_api_challenges(self):
        client.check_json({"status_code": 0, "data": [{"aweme_info": {
            "aweme_id": "10001", "description": "验证实验", "desc": "验证一下", "title": "登录体验",
            "author": {"description": "风控研究"}, "message": "登录体验", "video": {},
        }}]})
        client.check_json({"status_code": 0, "need_captcha": "0", "description": "验证实验"})
        for response in ({"need_verify": True}, {"data": {"need_captcha": True}},
                         {"type": "captcha"}, {"message": "请完成验证"},
                         {"status_code": 1, "status_msg": "请完成验证"}, {"is_login": False}):
            with self.subTest(response=response), self.assertRaises(client.Stop):
                client.check_json(response)

    async def test_douyin_timeout_keeps_earlier_favorite_and_watches_next(self):
        settings = dict(min_gap_minutes=10, prefer_tags=[], avoid_tags=[],
                        blocked_words=[], share_min_score=8.5)
        plugin = SimpleNamespace(
            _terminating=False, _services=SimpleNamespace(data_dir=self.root),
            _raw_config={"douyin_surf": {"enabled": True, "share_enabled": True}},
            surf=SimpleNamespace(settings=settings, _quiet=AsyncMock(return_value=False)),
        )
        surf = service.DouyinSurf(plugin)
        video = dict(duration=5000, play_addr={"url_list": ["https://media.douyinvod.com/example.mp4"]})
        surf.read = AsyncMock(return_value=[dict(aweme_id=str(n), video=video) for n in range(10001, 10004)])
        favorite = dict(share=True, reaction="示例", evidence_level="visual_only", score=10)
        surf.watch = AsyncMock(side_effect=[favorite, TimeoutError(), dict(favorite, score=9)])
        surf.share = AsyncMock()
        now = datetime(2026, 1, 1, 12)
        with patch.object(service, "schedule_times", return_value=[now]), self.assertLogs(service.log.name):
            await surf.tick(now)
        history = json.loads(surf.file.read_text("utf8"))["history"]
        self.assertEqual([item["id"] for item in history], ["10001", "10003"])
        self.assertEqual([call.args[0]["id"] for call in surf.share.await_args_list], ["10001"])

    async def test_wechat_only_route_survives_empty_or_unavailable_history(self):
        wechat = "wechat:PrivateMessage:demo"
        scope = SimpleNamespace(platform="wechat", native_scope_id="demo")
        route = SimpleNamespace(scope=scope, key="room")
        session = SimpleNamespace(runtime=SimpleNamespace(database_path=self.root / "history.db"))
        gate = share_gate.ShareGate(SimpleNamespace(), self.root, lambda: ("", wechat), {"route_mode": "wechat_only"})
        self.addAsyncCleanup(gate.close)
        with (
            patch.object(share_gate, "mobile_target_context", AsyncMock(return_value=(session, None, route))),
            patch.object(share_gate, "_companion_history", return_value=({wechat: 0}, 4, [])) as history,
        ):
            self.assertEqual(await gate._route_history("", wechat, 10), (wechat, 4, []))
            with self.assertLogs(share_gate.logger.name):
                history.side_effect = sqlite3.OperationalError()
                self.assertEqual(await gate._route_history("", wechat, 10), (wechat, 0, []))
                gate.route_mode = "qq_only"
                self.assertFalse((await gate._route_history("", wechat, 10))[0])

    def test_bare_bv_preserves_and_normalizes_page(self):
        text = f"看下 {BVID}?p=2，另一个是 {BVID}?p=1。"
        _, targets, _ = discussion._classify_links([], set(), text)
        self.assertEqual(targets, {BVID + "?p=2": BVID + "?p=2", BVID: BVID})
        for invalid in ("0", "01", "1a", "1000000", ""):
            self.assertFalse(discussion._classify_links([], set(), f"{BVID}?p={invalid}")[1])


if __name__ == "__main__":
    unittest.main()
