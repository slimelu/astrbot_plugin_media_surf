"""Offline regression tests for the stock AstrBot host, login and migrations."""

import json
import secrets
import sqlite3
import sys
import unittest
from contextlib import closing
from contextvars import ContextVar
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, patch

from astrbot.core.agent.tool import FunctionTool, ToolSet
from astrbot.core.agent.message import TextPart
from astrbot.core.config import AstrBotConfig
from astrbot.core.message.components import Forward, Reply, Video
from astrbot.core.provider.entities import ProviderRequest

ROOT = Path(__file__).resolve().parents[1]
if __name__ == "__main__":
    sys.path.insert(0, str(ROOT.parent))

from astrbot_plugin_media_surf import main
from astrbot_plugin_media_surf.tools import migrate
from astrbot_plugin_media_surf.media import companion_bridge, overseas_router, xhs_source
from astrbot_plugin_media_surf.media.core.config import PluginConfig
from astrbot_plugin_media_surf.media.douyin_surf import login
from astrbot_plugin_media_surf.media.parsing import card_unpacker
from astrbot_plugin_media_surf.media.tools import native_tool_image, vision_url


def event_with(*messages, raw=None, action=None):
    extra = {}
    return NS(
        unified_msg_origin="test:FriendMessage:demo", message_str="",
        get_messages=lambda: list(messages), message_obj=NS(raw_message=raw, message_str=""),
        bot=NS(call_action=action), get_extra=extra.get, set_extra=extra.__setitem__,
        is_private_chat=lambda: True, get_group_id=lambda: "",
    )


def plugin_with(config, stars=()):
    plugin = object.__new__(main.MediaSurfPlugin)
    plugin._terminating = False
    plugin._media_requests = set()
    plugin._owner_document_ingress = None
    plugin._services = NS(config=config, astrbot_context=NS(get_all_stars=lambda: stars),
                          video_cache=None, record_media=lambda *a, **kw: None)
    plugin._tag = main.logger
    plugin.surf = NS(settings={"owner_umo": ""})
    plugin.tieba_dive = NS(config={})
    return plugin


class HostTests(unittest.IsolatedAsyncioTestCase):
    async def test_stock_runner_supports_image_and_overseas_tools(self):
        provider = NS(provider_config={"modalities": ["image", "text"]})
        context = NS(get_using_provider=lambda *args: provider)
        config = PluginConfig()
        with patch.object(native_tool_image, "runner", NS()):
            supports = native_tool_image.supports_tool_images
            self.assertTrue(supports(provider))
            self.assertFalse(supports(NS(provider_config={"modalities": ["text"]})))
            self.assertTrue(supports(NS(provider_config=None)))
            self.assertFalse(supports(None))
            reader = vision_url.ImageUrlReader(context, lambda: config)
            self.assertIsInstance(await reader.read_image_url(event_with(), ""), str)
            services = NS(config=config, astrbot_context=context, video_cache=None,
                          discussion=NS(scope_for_event=AsyncMock(return_value="session")))
            with patch.object(overseas_router, "read", AsyncMock(return_value={"basis": "unavailable"})):
                result = await overseas_router.read_overseas(services, event_with(), "https://youtu.be/abcdefghijk")
                self.assertIsInstance(result, str)

    def test_explicit_runner_image_policy_has_priority(self):
        flag = ContextVar("images", default=False)
        with patch.object(native_tool_image, "runner", NS(tool_image_supported=flag)):
            self.assertFalse(native_tool_image.supports_tool_images(NS(provider_config={})))
            flag.set(True)
            self.assertTrue(native_tool_image.supports_tool_images(None))
        with patch.object(native_tool_image, "runner", NS(tool_image_supported=False)):
            self.assertFalse(native_tool_image.supports_tool_images(NS(provider_config={})))

    async def test_onebot_quote_requires_same_message_account_and_conversation(self):
        xml = {"type": "xml", "data": {"data": "<msg><title>示例卡片</title></msg>"}}
        scope = dict(message_type="group", self_id=1, group_id=2, user_id=3)
        message = dict(scope, message_id=-5, message=[xml])
        parts = [Reply(id="-5", sender_id="3")]

        async def resolve(current, reply):
            event = event_with(*parts, raw=current, action=AsyncMock(return_value={"data": reply}))
            return await card_unpacker._resolve_quoted_xml(event, (parts, current))

        recovered = await resolve(scope, message)
        self.assertIn("示例卡片", card_unpacker.collect_components(recovered)[1])
        for change in (dict(group_id=3), dict(message_id=5), dict(self_id=2), dict(message_type="private")):
            self.assertFalse(await resolve(scope, {**message, **change}))
        private = dict(message_type="private", self_id=1, user_id=3)
        reply = dict(private, message_id=-5, message=[xml])
        self.assertTrue(await resolve(private, reply))
        self.assertFalse(await resolve(private, dict(reply, user_id=4)))
        self.assertFalse(await resolve(private, dict(reply, sender={"user_id": 4})))
        self.assertTrue(await resolve(private, dict(reply, group_id="0", sender={"user_id": 3})))
        self.assertTrue(await resolve(private, dict(reply, user_id=1, target_id=3)))
        self.assertFalse(await resolve(private, dict(reply, user_id=1, target_id=4)))
        self.assertFalse(await resolve(private, dict(reply, user_id=1)))

    async def test_owner_documents_are_lazy_and_filtered_when_disabled(self):
        plugin = plugin_with(main._plugin_config({}))
        self.assertFalse(plugin._services.config.enable_owner_documents)
        name = "media_surf_read_owner_document"
        tools = ToolSet([FunctionTool(name=n, description=n, parameters={"type": "object"})
                         for n in (name, "mcp__markitdown-mcp__" + name, "other")])
        request = ProviderRequest(func_tool=tools)
        await plugin.add_verified_attachment(event_with(), request)
        self.assertEqual(list(request.func_tool.names()), ["other"])
        self.assertIsNone(plugin._owner_document_ingress)
        plugin._services.config = main._plugin_config({"discussion": {"enable_owner_documents": True}})
        request.func_tool = tools
        await plugin.add_verified_attachment(event_with(), request)
        self.assertIsNotNone(plugin._owner_document_ingress)
        self.assertEqual(list(request.func_tool.names()), ["other"])

    async def test_native_attachment_enters_pipeline_only_in_host_temp(self):
        plugin = plugin_with(PluginConfig())
        with TemporaryDirectory() as work:
            root = Path(work)
            allowed = root / "host"
            allowed.mkdir()
            local = allowed / "sample.mp4"
            local.write_bytes(b"video")
            other = root / "other.mp4"
            other.write_bytes(b"unrelated")
            event = event_with(Video.fromFileSystem(local), Video.fromFileSystem(other))
            req = ProviderRequest(extra_user_content_parts=[TextPart(text=f"[Video Attachment: name sample.mp4, path {local}]")])
            pipeline = NS(describe=AsyncMock(return_value={"text": "本地视频证据"}))
            with (patch("astrbot.core.utils.astrbot_path.get_astrbot_temp_path", return_value=str(allowed)),
                  patch.object(companion_bridge, "_video_pipeline", return_value=pipeline)):
                await plugin.materialize_card_text(event)
                await plugin.add_verified_attachment(event, req)
            self.assertEqual([c.args[0] for c in pipeline.describe.await_args_list], [local])
            evidence = "".join(part.text for part in req.extra_user_content_parts)
            self.assertIn("本地视频证据", evidence)
            self.assertNotIn(str(local), evidence)

    async def test_forward_only_message_reuses_nodes_and_obeys_limits(self):
        rows = [{"type": "video", "data": {"url": f"https://example.org/{n}.mp4"}} for n in range(3)]

        async def describe(source, *, load, **kwargs):
            async with load() as (path, _, _):
                self.assertEqual(path.read_bytes(), b"sample")
            self.assertFalse(path.exists())
            return {"text": "转发视频证据"}

        for cards in (True, False):
            with self.subTest(cards=cards):
                action = AsyncMock(return_value={"messages": [{"message": rows}]})
                event = event_with(Forward(id="sample"), action=action)
                plugin = plugin_with(PluginConfig(enable_card_unpacker=cards, forward_video_limit=1))
                request = ProviderRequest()
                pipeline = NS(describe=AsyncMock(side_effect=describe))
                with (patch.object(companion_bridge, "_video_pipeline", return_value=pipeline),
                      patch.object(companion_bridge, "_fetch_public_video", AsyncMock(return_value=b"sample"))):
                    await plugin.materialize_card_text(event)
                    self.assertTrue(event.message_str)
                    await plugin.add_verified_attachment(event, request)
                self.assertEqual(action.await_count, 1)
                self.assertEqual(pipeline.describe.await_count, 1)
                self.assertIn("转发视频证据", "".join(part.text for part in request.extra_user_content_parts))

    async def test_no_standalone_video_when_companion_or_policy_owns_turn(self):
        companion = NS(name="astrbot_plugin_private_companion", star_cls=object())
        for plugin in [plugin_with(PluginConfig(), [companion]), plugin_with(PluginConfig(enable_native_video_read=False)),
                       plugin_with(PluginConfig(group_list=("room",)))]:
            event = event_with(Video.fromURL("https://example.org/sample.mp4"))
            event.unified_msg_origin = "test:GroupMessage:room"
            request = ProviderRequest()
            pipeline = NS(describe=AsyncMock(return_value={"text": "视频"}))
            with patch.object(companion_bridge, "_video_pipeline", return_value=pipeline):
                await plugin.materialize_card_text(event)
                await plugin.add_verified_attachment(event, request)
            self.assertFalse(request.extra_user_content_parts)
            pipeline.describe.assert_not_awaited()


class LoginTests(unittest.IsolatedAsyncioTestCase):
    async def test_chromium_profile_layouts_both_reach_session_reader(self):
        for filename in ("Cookies", "Network/Cookies"):
            with self.subTest(filename=filename), TemporaryDirectory() as directory:
                root = Path(directory)
                self.assertIsNone(await login.session(root))
                marker = root / "douyin_profile" / "Default" / filename
                marker.parent.mkdir(parents=True)
                marker.touch()
                self.assertEqual(login.diagnostics(root)["profile_status"], "ready")
                with patch.object(login, "_open", AsyncMock(return_value="ok")), patch.object(login, "_cleanup"):
                    self.assertEqual(await login.session(root), "ok")

    async def test_xhs_non_windows_retries_in_memory_and_honors_logout(self):
        note_id = "a" * 24
        url = "https://www.xiaohongshu.com/explore/" + note_id
        note = {"noteId": note_id, "title": "示例笔记"}
        state = {"note": {"noteDetailMap": {note_id: {"note": note}}}}
        page = "window.__INITIAL_STATE__=" + json.dumps(state) + "</script>"
        for system in ("linux", "darwin"):
            with self.subTest(system=system), TemporaryDirectory() as directory:
                rows = [{"domain": ".xiaohongshu.com", "name": "web_session", "value": secrets.token_hex(8)}]
                browser = NS(_context=NS(cookies=AsyncMock(side_effect=[rows, []])))
                with (patch.object(sys, "platform", system),
                      patch.dict(sys.modules, browser_agent_tools=NS(_browser=browser)),
                      patch.object(xhs_source, "_protect", side_effect=AssertionError),
                      patch.object(xhs_source, "_unprotect", side_effect=AssertionError)):
                    owner = "test:FriendMessage:owner"
                    source = xhs_source.XhsSource(directory, get_config=lambda: PluginConfig(owner_qq_umo=owner))
                    source._fetch = AsyncMock(side_effect=[(403, {}, ""), (200, {}, page)])
                    result = await source.read(url, umo=owner)
                    self.assertTrue(result["used_login"])
                    self.assertEqual(result["title"], note["title"])
                    self.assertTrue(bool(source._cookie_header(url)))
                    self.assertEqual(await source.refresh_cookies(), 0)
                    self.assertFalse(source._cookie_header(url))
                    self.assertEqual(list(Path(directory).iterdir()), [])


class SchemaTests(unittest.TestCase):
    def test_previous_pair_of_hidden_defaults_is_not_an_explicit_opt_in(self):
        old = {"discussion": {"enable_owner_documents": True}, "enable_owner_documents": True}
        self.assertFalse(main._plugin_config(migrate.group_legacy_config(old)).enable_owner_documents)
        self.assertFalse(main._plugin_config({"discussion": {"enable_owner_documents": None}}).enable_owner_documents)
        self.assertTrue(main._plugin_config({"discussion": {"enable_owner_documents": True}}).enable_owner_documents)

    def test_grouped_document_opt_out_wins_over_deprecated_flat_default(self):
        raw = {"discussion": {"enable_owner_documents": False}, "enable_owner_documents": True}
        grouped = migrate.group_legacy_config(raw)
        self.assertFalse(grouped["discussion"]["enable_owner_documents"])
        self.assertFalse(main._plugin_config(grouped).enable_owner_documents)

    def test_stock_host_preserves_legacy_restrictions_after_schema_pruning(self):
        schema = json.loads((ROOT / "_conf_schema.json").read_text("utf-8"))
        # StarManager imports the plugin, then normalizes the file, then calls its constructor.
        raw = {"ENABLE_DOUYIN_READ": False, "allowed_groups": ["allowed"],
               "discussion": {"enable_douyin_read": True}, "access": {"OWNER_QQ_UMO": "demo"},
               "tieba_dive": {"bars": ["示例"], "BARS": []}}
        with TemporaryDirectory() as directory:
            path = Path(directory) / "sample.json"
            path.write_text(json.dumps(raw), "utf-8")
            pending = main._legacy_settings(path)
            with patch.object(main, "_pending_settings", pending):
                config = AstrBotConfig(config_path=str(path), schema=schema)
                loaded = main._plugin_config(config)
                self.assertFalse(loaded.enable_douyin_read)
                self.assertEqual(loaded.group_list, ("allowed",))
                self.assertEqual(loaded.owner_qq_umo, "demo")
                self.assertEqual(config["tieba_dive"]["BARS"], ["示例"])
                self.assertFalse(loaded.enable_owner_documents)
                again = AstrBotConfig(config_path=str(path), schema=schema)
                self.assertEqual(main._plugin_config(again), loaded)
                self.assertFalse(main._legacy_settings(path))

    def test_grouped_schema_without_case_duplicates(self):
        def unique(pairs):
            self.assertEqual(len({key.casefold() for key, _ in pairs}), len(pairs))
            return dict(pairs)

        schema = json.loads((ROOT / "_conf_schema.json").read_text("utf-8"), object_pairs_hook=unique)
        self.assertTrue(all(section["type"] == "object" for section in schema.values()))
        self.assertIs(schema["discussion"]["items"]["enable_owner_documents"]["default"], False)
        self.assertEqual(len(schema["discussion"]["items"]["disabled_platforms"]["options"]), 13)
        config = PluginConfig.from_mapping({"ENABLE_DOUYIN_READ": False, "allowed_groups": ["demo"]})
        self.assertFalse(config.enable_douyin_read)
        self.assertEqual(config.group_list, ("demo",))


class MigrationTests(unittest.TestCase):
    def setUp(self):
        work = TemporaryDirectory()
        self.addCleanup(work.cleanup)
        self.root = Path(work.name)
        self.host = self.root / "source"
        self.destination = self.root / "out"
        self.config = self.root / "out.json"
        (self.host / "config").mkdir(parents=True)

    def source(self, name, config):
        path = self.host / "plugin_data" / name
        path.mkdir(parents=True)
        (self.host / "config" / f"{name}_config.json").write_text(json.dumps(config), "utf-8")
        return path

    def dual_source(self):
        bili = self.source(migrate.LEGACY_PLUGIN, {
            key: secrets.token_hex(8) for key in migrate.COOKIE_KEYS.values()
        })
        watches = [{"bvid": "BV1234567890", "title": "相同标题", "page": n, "time": n}
                   for n in range(1, 202)]
        for name in migrate.LEGACY_FILES:
            (bili / name).write_text(json.dumps(watches if name == "watch_log.json" else {}), "utf-8")
        with closing(sqlite3.connect(bili / "bilibot.sqlite3")) as db:
            db.execute("CREATE TABLE actions (key TEXT, updated_at INTEGER)")
        tieba = self.source(migrate.TIEBA_PLUGIN, {"BARS": ["示例"]})
        for name in migrate.TIEBA_FILES:
            value = {"BDUSS": secrets.token_hex(8)} if name == "credentials.json" else {}
            (tieba / name).write_text(json.dumps(value), "utf-8")
        with closing(sqlite3.connect(tieba / migrate.TIEBA_DB)) as db:
            db.execute("CREATE TABLE example (id INTEGER)")

    def test_dual_source_201_pages_in_both_searches_and_repeat(self):
        self.dual_source()
        result = migrate.migrate(self.host, self.destination, self.config, dry_run=True)
        self.assertEqual((result["canonical"], result["fts_bv"], result["fts_chinese"]), (201, 201, 201))
        with migrate.SurfStore(self.destination) as db:
            for query in ("BV1234567890", "相同标题"):
                page = db.recall(query=query, offset=200)
                self.assertEqual([row["page"] for row in page], [1])
        self.assertTrue(migrate.migrate(self.host, self.destination, self.config, dry_run=True)["already_migrated"])

    def test_migration_verifies_all_pages_without_fts5(self):
        self.dual_source()

        class PlainStore(migrate.SurfStore):
            def __init__(self, directory):
                super().__init__(directory)
                self._has_fts5 = False
                self.conn.execute("DROP TABLE IF EXISTS watch_fts")

        with patch.object(migrate, "SurfStore", PlainStore):
            result = migrate.migrate_bili(self.host, self.destination, self.config, dry_run=True)
        self.assertEqual(result["canonical"], 201)
        self.assertEqual(result["fts_chinese"], 201)

    def test_failed_late_verification_keeps_destination_and_config_unchanged(self):
        self.dual_source()
        self.destination.mkdir()
        (self.destination / "keep").write_bytes(b"original")
        self.config.write_bytes(b'{"general":{}}')
        with patch.object(migrate, "backup_tieba", side_effect=ValueError("reconciliation")):
            with self.assertRaisesRegex(ValueError, "reconciliation"):
                migrate.migrate(self.host, self.destination, self.config)
        self.assertEqual([p.name for p in self.destination.iterdir()], ["keep"])
        self.assertEqual(self.config.read_bytes(), b'{"general":{}}')

    def test_single_legacy_plugin_copies_nested_data_and_groups_config(self):
        for name in migrate.DSH_PLUGINS:
            with self.subTest(name=name), TemporaryDirectory() as work:
                self.host = Path(work) / "data"
                (self.host / "config").mkdir(parents=True)
                source = self.source(name, {"enable_douyin_read": False, "access": {"OWNER_QQ_UMO": "demo"},
                                            "tieba_dive": {"bars": ["示例"]}, "custom": {"keep": True}})
                (source / "nested").mkdir()
                original = source / "nested" / "saved"
                original.write_bytes(b"data")
                target, config = Path(work) / "out", Path(work) / "out.json"
                migrate.migrate(self.host, target, config, dry_run=True)
                self.assertEqual((target / "nested" / "saved").read_bytes(), b"data")
                self.assertEqual(original.read_bytes(), b"data")
                settings = json.loads(config.read_bytes())
                self.assertFalse(settings["discussion"]["enable_douyin_read"])
                self.assertEqual(settings["access"]["owner_qq_umo"], "demo")
                self.assertEqual(settings["tieba_dive"]["BARS"], ["示例"])
                self.assertTrue(settings["custom"]["keep"])
                self.assertTrue(migrate.migrate(self.host, target, config, dry_run=True)["already_migrated"])
                with self.assertRaises(ValueError):
                    migrate.migrate(self.host, source, config)

    def test_config_swap_error_undoes_data_swap(self):
        legacy_short = next(name for name in migrate.DSH_PLUGINS if not name.startswith("astrbot_plugin_"))
        self.source(legacy_short, {}).joinpath("sample").write_bytes(b"data")
        replace = migrate.os.replace

        def fail_config(src, dst):
            if Path(dst) == self.config:
                raise PermissionError("config busy")
            return replace(src, dst)

        with patch.object(migrate.os, "replace", side_effect=fail_config):
            with self.assertRaises(PermissionError):
                migrate.migrate(self.host, self.destination, self.config)
        self.assertFalse(self.destination.exists())
        self.assertFalse(self.config.exists())

    def test_short_data_directory_and_full_plugin_config_can_be_paired(self):
        legacy_short = next(name for name in migrate.DSH_PLUGINS if not name.startswith("astrbot_plugin_"))
        source = self.source(f"astrbot_plugin_{legacy_short}", {"general": {"processing_timeout": 45}})
        source.rename(source.with_name(legacy_short))
        migrate.migrate(self.host, self.destination, self.config, dry_run=True)
        self.assertEqual(json.loads(self.config.read_bytes())["general"]["processing_timeout"], 45)

    def test_late_config_swap_error_restores_existing_tree_and_config(self):
        self.dual_source()
        self.destination.mkdir()
        (self.destination / "keep").write_bytes(b"original")
        self.config.write_bytes(b"{}")
        replace = migrate.os.replace

        def fail_config(src, dst):
            if Path(dst) == self.config:
                raise PermissionError("config busy")
            return replace(src, dst)

        with patch.object(migrate.os, "replace", side_effect=fail_config):
            with self.assertRaises(PermissionError):
                migrate.migrate(self.host, self.destination, self.config)
        self.assertEqual([p.name for p in self.destination.iterdir()], ["keep"])
        self.assertEqual(self.config.read_bytes(), b"{}")

    def test_original_is_retained_even_when_rollback_rename_is_blocked(self):
        self.dual_source()
        self.destination.mkdir()
        (self.destination / "keep").write_bytes(b"original")
        replace = migrate.os.replace
        backups = []

        def fail_publish_and_restore(src, dst):
            if Path(src) == self.destination:
                backups.append(Path(dst))
            if Path(dst) == self.destination:
                raise PermissionError("destination busy")
            return replace(src, dst)

        with patch.object(migrate.os, "replace", side_effect=fail_publish_and_restore):
            with self.assertRaises(PermissionError):
                migrate.migrate(self.host, self.destination, self.config)
        self.assertTrue(any((p / "keep").is_file() for p in backups))


if __name__ == "__main__":
    unittest.main()
