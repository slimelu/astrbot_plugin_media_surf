import asyncio
import json
from pathlib import Path
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, Mock

import pytest

from astrbot_plugin_media_surf.media.core.config import PluginConfig, persona_name
from astrbot_plugin_media_surf.media.tieba_dive.jobs import Dive
from astrbot_plugin_media_surf.media.tieba_dive.service import TiebaConfig


def test_install_does_not_opt_in_to_jobs_or_outbound():
    schema = json.loads((Path(__file__).parents[1] / "_conf_schema.json").read_text("utf-8"))
    for section in ("bili_surf", "tieba_dive", "douyin_surf", "hot_topics"):
        items = schema[section]["items"]
        for key in ("enabled", "share_enabled"):
            assert items[key]["default"] is False
    tieba = schema["tieba_dive"]["items"]
    assert schema["summary"]["items"]["enable_bcut"]["default"] is False
    assert PluginConfig().enable_bcut is False
    assert PluginConfig.from_mapping({"enable_bcut": True, "summary": {"enable_bcut": False}}).enable_bcut is False
    assert PluginConfig.from_mapping({"summary": {"enable_bcut": True}}).enable_bcut is True
    assert schema["discussion"]["items"]["enable_native_video_api"]["default"] is False
    assert tieba["ENABLE_ROAM"]["default"] is False
    assert not tieba["BARS"]["default"]
    for key in ("ENABLE_NEW_THREAD", "ENABLE_REPLY", "ENABLE_LIKE", "ENABLE_SIGN"):
        assert tieba[key]["default"] is False
    assert all(x.get("invisible") for key, x in schema["discussion"]["items"].items() if key.startswith("enable_")
               and key != "enable_owner_documents")


def test_old_fixed_plan_is_never_rewritten_or_turned_into_auto():
    original = {"AUTO_SCHEDULE": False, "FIXED_ROUND_TIMES": ["20:30"], "BARS": ["示例"]}
    config = TiebaConfig({"tieba_dive": original.copy()})
    config.upgrade_schedule()
    assert config.get("schedule_mode") == "fixed"
    assert config["FIXED_ROUND_TIMES"] == ["20:30"]
    assert config.root["tieba_dive"] == original


def test_only_public_display_name_is_used():
    assert persona_name(NS()) == "机器人"
    assert persona_name(NS(get_config=lambda: {"agent": {"config": {
        "persona": {"persona_id": "示例角色", "system_prompt": "private"}}}})) == "示例角色"


@pytest.mark.asyncio
async def test_unlisted_bar_cannot_be_published_to_or_liked():
    dive = object.__new__(Dive)
    dive.config = {"enabled": True, "BARS": ["允许的吧"], "ENABLE_NEW_THREAD": True, "ENABLE_LIKE": True}
    dive.write = asyncio.Lock()
    dive.writable = lambda: True
    dive.client = NS(agree=AsyncMock(), create_thread=AsyncMock(), sign=AsyncMock())
    dive.store = Mock()
    dive.store.thread_available.return_value = False
    assert not (await dive.publish_thread("其他吧", "标题", "内容", manual=True))[0]
    dive.store.thread_available.assert_not_called()
    assert await dive.sign_bars(manual=True) == 0
    dive.client.sign.assert_not_called()
    await dive.maybe_like("123", {"bar": "其他吧", "uid": "abc"}, manual=True)
    dive.client.agree.assert_not_called()


@pytest.mark.asyncio
async def test_automatic_thread_chooses_only_a_configured_bar_with_quota():
    dive = object.__new__(Dive)
    dive.client = None
    dive.config = {"enabled": True, "BARS": ["甲", "乙"], "ENABLE_NEW_THREAD": True}
    dive.store = NS(thread_available=lambda bar, *a: bar == "乙", roam_read_only=lambda bar: False)
    dive.writable = lambda: True
    dive.materials = AsyncMock(return_value=[])
    dive.gallery = NS(prompt_context=lambda **kwargs: "")
    dive.prompt_secrets = lambda: ()
    dive.rules_material = lambda bar: bar
    dive.model = AsyncMock(return_value='{"action":"post","title":"标题","content":"正文"}')
    dive.publish_thread = AsyncMock(return_value=(True, ""))
    assert await dive.maybe_create_thread()
    assert dive.publish_thread.await_args.args[0] == "乙"
    dive.config["BARS"] = []
    assert not await dive.maybe_create_thread()


def test_tieba_explicit_clear_does_not_resurrect_legacy_settings():
    raw = {"tieba_dive": {"bars": ["示例"], "provider_id": "example", "BARS": [], "PROVIDER_ID": ""}}
    config = TiebaConfig(raw)
    assert config["BARS"] == ["示例"] and config["PROVIDER_ID"] == "example"
    config.update(BARS=[], PROVIDER_ID="")
    config.save_config()
    again = TiebaConfig(raw)
    assert again["BARS"] == [] and again["PROVIDER_ID"] == ""


@pytest.mark.asyncio
async def test_bili_recall_only_reads_in_an_authorized_owner_session():
    from astrbot_plugin_media_surf.main import MediaSurfPlugin
    from astrbot_plugin_media_surf.media.core.config import PluginConfig
    owner = "demo:FriendMessage:owner"
    plugin = object.__new__(MediaSurfPlugin)
    plugin._terminating = False
    plugin._media_requests = set()
    plugin._services = NS(config=PluginConfig(owner_qq_umo=owner))
    plugin.context = NS(get_platform_inst=lambda pid: NS(meta=lambda: NS(id=pid), self_id="bot-1"))
    plugin.surf = NS(recall=Mock(return_value=[{"title":"示例"}]), settings={"owner_umo":""})
    plugin.tieba_dive = NS(config={})
    def event(umo, group=""):
        platform, _, sender = umo.partition(":")
        _, _, sender = sender.partition(":")
        return NS(
            unified_msg_origin=umo, get_group_id=lambda: group, is_private_chat=lambda: not group,
            get_platform_id=lambda: platform, get_sender_id=lambda: sender, get_self_id=lambda: "bot-1",
        )
    for scope in (event("demo:FriendMessage:guest"), event("demo:GroupMessage:room", "room")):
        assert "示例" not in await plugin.bili_recall(scope)
    plugin.surf.recall.assert_not_called()
    assert "示例" in await plugin.bili_recall(event(owner))
    plugin._services.config = PluginConfig.from_mapping({"owner_qq_umo": owner, "disabled_platforms":["B站"]})
    assert "示例" not in await plugin.bili_recall(event(owner))
    plugin.surf.recall.assert_called_once()


@pytest.mark.asyncio
async def test_hot_share_revocation_during_generation_is_immediate(tmp_path, monkeypatch):
    from astrbot_plugin_media_surf.media import hot_topics
    gate = NS(preview=AsyncMock(return_value=("private", [])), send=AsyncMock(return_value=False))
    brief = hot_topics.HotTopics(NS(), gate, tmp_path, lambda: "", settings={"enabled":True, "share_enabled":True})
    brief._window = lambda: "morning"
    brief._detail = AsyncMock(return_value="摘要")
    row = dict(day="today",item_id=1,title="新闻",original_title="新闻",source="本地",note="摘要",
               url="https://example.org/news",shared=False)
    async def generate(*args, **kwargs):
        brief.share_enabled = False
        return "有趣的消息"
    monkeypatch.setattr(hot_topics, "chat_with_fallback", generate)
    await brief._share("morning", [row], {}, {"existing_id":1}, [])
    gate.send.assert_not_awaited()


@pytest.mark.asyncio
async def test_pausing_all_shares_stops_pending_delivery_before_reservation(tmp_path, monkeypatch):
    from datetime import datetime
    from astrbot_plugin_media_surf.media.core import host_bridge
    from astrbot_plugin_media_surf.media.core.share_gate import ShareGate
    ctx = NS(send_message=AsyncMock(return_value=True))
    gate = ShareGate(ctx, tmp_path, lambda: ("qq:FriendMessage:11",""),
                     clock=lambda:datetime(2026, 1, 2, 12).timestamp())
    async def cancel(*args):
        gate.daily_limit = 0
        return None
    monkeypatch.setattr(host_bridge, "_share_conversation_id", cancel)
    try:
        assert not await gate.send("hot", "新闻", "", "", "有趣的消息", "demo")
        ctx.send_message.assert_not_awaited()
        gate.daily_limit = 4
        assert await gate.preview("hot", operation_key="demo")
    finally:
        await gate.close()


def test_upgrade_preserves_manual_schedule_custom_values_and_opt_out():
    from astrbot_plugin_media_surf.tools.migrate import legacy_settings

    current = {"schedule_mode": "manual", "manual_times": "18:45", "strategy": "subtitle_only",
               "pm_enabled": False, "chat_topics": False, "watchlist_callback_enabled": False,
               "extension_field": ["保留原值"]}
    saved = legacy_settings({"ENABLE_PRIVATE_MESSAGES": True}, {}, dict(current), {})
    assert all(saved[key] == val for key, val in current.items())
    assert not saved["enabled"] and not saved["share_enabled"]


def test_switch_list_covers_all_thirteen_platforms():
    from astrbot_plugin_media_surf.media.core.config import PLATFORMS, PluginConfig, platform_enabled

    schema = json.loads((Path(__file__).parents[1] / "_conf_schema.json").read_text("utf8"))
    options = schema["discussion"]["items"]["disabled_platforms"]["options"]
    assert len(options) == len(PLATFORMS) == 13
    for label, key in PLATFORMS.items():
        assert label in options
        config = PluginConfig.from_mapping({"discussion": {"disabled_platforms": [label]}})
        assert not platform_enabled(config, key)
        assert all(platform_enabled(config, other) for other in PLATFORMS.values() if other != key)


async def test_tieba_without_companion(monkeypatch, tmp_path):
    from astrbot_plugin_media_surf.media.tieba_dive import materials, media

    monkeypatch.delenv("MEDIA_SURF_COMPANION_DB", raising=False)
    monkeypatch.delenv("MEDIA_SURF_COMPANION_RUNTIME", raising=False)
    rows = Mock(side_effect=AssertionError("unexpected database read"))
    monkeypatch.setattr(materials, "_rows", rows)
    assert not materials.load_materials(None, tmp_path, {"news"})
    assert media.avatar_reference(tmp_path, "role") == ""
    assert await media._draw_companion(tmp_path, "", [], meme=False, include_self=False) is None
    rows.assert_not_called()
