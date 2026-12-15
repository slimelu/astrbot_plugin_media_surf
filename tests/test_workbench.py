import json
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, Mock

import pytest
from astrbot_plugin_media_surf import webui
from astrbot_plugin_media_surf.media.bili_surf.settings import normalize_settings
from astrbot_plugin_media_surf.media.core.config import PluginConfig
from astrbot_plugin_media_surf.media.core.surf_clock import build_clock


@pytest.fixture
def panel(monkeypatch):
    raw = {"access": {"allowed_groups": ["111"]},
           "hot_topics": {"fallback_proxy": "https://credentials.invalid", "rss_feeds": ["keep"]},
           "bili_surf": {"unknown_setting": 23, "owner_umo": "demo:FriendMessage:example-owner"},
           "douyin_surf": {"provider_id": "custom"},
           "share_gate": {"daily_limit": 3}}
    dy = NS(apply_settings=AsyncMock())
    services = NS(config=PluginConfig.from_mapping(raw), video_cache=Mock(), douyin_surf=dy)
    surf = NS(settings=normalize_settings(raw["bili_surf"]), apply_settings=AsyncMock())
    plugin = NS(_services=services, _raw_config=raw, surf=surf, share_gate=NS(),
                hot_topics=NS(enabled=False, start=Mock(), stop=AsyncMock()), context=NS())
    ui = webui.WebUI(plugin)
    ui._active = True
    ui._build_schedule_summary = Mock(return_value={})
    monkeypatch.setattr(webui, "_ok", lambda data, **kw: data)
    monkeypatch.setattr(webui, "error_response", lambda text, status_code: {"status": status_code})
    return ui


@pytest.mark.asyncio
async def test_only_configured_gateway_is_probed(panel, monkeypatch):
    from astrbot_plugin_media_surf.media.core import llm_client
    monkeypatch.setattr(llm_client, "CODEX_PORT", 18080)
    monkeypatch.setattr(webui, "CODEX_PORT", 18080)
    probe = AsyncMock(return_value=True)
    monkeypatch.setattr(webui, "_gateway_up", probe)
    ctx = panel.plugin.context
    p = NS(provider_config={"api_base": "https://example.com/v1"})
    ctx.get_all_providers = lambda: [p]
    assert await panel._gateway_status() is None
    probe.assert_not_awaited()
    p.provider_config["api_base"] = f"http://localhost:{webui.CODEX_PORT}/v1"
    assert (await panel._gateway_status())["up"] is True
    probe.assert_awaited_once_with(webui.CODEX_PORT)


@pytest.mark.asyncio
async def test_settings_are_redacted_and_only_supplied_fields_change(panel):
    payload = panel._redacted_config_payload()
    assert payload["media"]["access_mode"] == "whitelist"
    assert payload["media"]["group_list"] != ["111"]
    assert "example-owner" not in json.dumps(payload) and "credentials.invalid" not in json.dumps(payload)
    result = await panel._save_config({
        "media": {"disabled_platforms": ["YouTube", "B站"], "access_mode": "whitelist",
                  "group_list": payload["media"]["group_list"] + ["222"]},
        "surf": {"enabled": False}, "douyin_surf": {"per_round_limit": 2},
        "hot_topics": {"enabled": True}, "share_gate": {"daily_limit": 0, "qq_video_card": False}})
    assert result.get("saved") is True
    raw = panel.plugin._raw_config
    assert panel.services.config.group_list == ("111", "222")
    assert not panel.services.config.enable_bilibili_read
    assert panel.services.config.disabled_platforms == ("youtube", "bilibili")
    assert raw["hot_topics"]["rss_feeds"] == ["keep"]
    assert raw["bili_surf"]["unknown_setting"] == 23
    assert raw["douyin_surf"] == {"provider_id": "custom", "per_round_limit": 2}
    assert not panel.plugin.share_gate.qq_video_card and panel.plugin.share_gate.daily_limit == 0
    panel.plugin.hot_topics.start.assert_called_once()
    panel.services.douyin_surf.apply_settings.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize("invalid", [
    {"douyin_surf": {"per_round_limit": 4}}, {"douyin_surf": {"enabled": 1}},
    {"share_gate": {"daily_limit": -1}}, {"share_gate": {"route_mode": "group"}},
    {"hot_topics": {"fallback_proxy": "http://internal.invalid"}},
    {"media": {"disabled_platforms": ["<b>"]}}, {"media": {"access_mode": "invalid"}},
])
async def test_bad_config_cannot_persist_partial_changes(panel, invalid):
    original = json.dumps(panel.plugin._raw_config)
    assert (await panel._save_config({"surf": {"enabled": True}, **invalid}))["status"] == 400
    assert json.dumps(panel.plugin._raw_config) == original


def test_clock_includes_douyin_and_does_not_require_companion():
    from datetime import datetime
    now = datetime(2026, 10, 20, 12, 0)
    surf = NS(db=NS(clock_activity=lambda *args: ([], [], [])), _account_hash=lambda: "")
    dashboard = {"companion_state": {}, "breaker": {"until": 0}, "running": False}
    result = build_clock(surf, normalize_settings({}), dashboard, now=now,
                         douyin={"watched_at": [now.timestamp() - 120, now.timestamp() - 60, 0],
                                 "due_at": now.timestamp() + 600})
    assert [(node["time"], node["status"], node["count"]) for node in result["douyin_nodes"]] == [
        ("11:58", "done", 2), ("12:10", "pending", 1)]
    assert "待连" not in result["companion_label"]


@pytest.mark.asyncio
async def test_old_disabled_platform_can_be_enabled_from_workbench(panel):
    raw = panel.plugin._raw_config
    raw.update(enable_zhihu_read=False, discussion={"enable_zhihu_read": True, "enable_douyin_read": False})
    panel.services.config = PluginConfig.from_mapping(raw)
    assert set(panel._redacted_config_payload()["media"]["disabled_platforms"]) == {"douyin", "zhihu"}
    assert (await panel._save_config({"media": {"disabled_platforms": ["公众号"]}}))["saved"]
    reloaded = PluginConfig.from_mapping(raw)
    assert reloaded.enable_zhihu_read and reloaded.enable_douyin_read and not reloaded.enable_wechat_article_read
    assert reloaded.disabled_platforms == ("wechat",)


@pytest.mark.asyncio
async def test_workbench_keeps_distinct_legacy_lists_until_an_explicit_edit(panel):
    raw = panel.plugin._raw_config
    raw["access"].update(group_list="111,222", access_mode="whitelist")
    panel.services.config = PluginConfig.from_mapping(raw)
    assert (await panel._save_config({"media": {"enable_bcut": False}}))["saved"]
    assert panel.services.config.allowed_groups == ("111",)
    assert (await panel._save_config({"media": {"group_list": ["333"]}}))["saved"]
    assert panel.services.config.group_list == ("333",)
    assert not panel.services.config.allowed_groups


@pytest.mark.asyncio
async def test_workbench_does_not_leave_shadow_values_after_host_resets(panel):
    raw = panel.plugin._raw_config
    raw.update(disabled_platforms=[], video_visual_provider_id="", access_mode="blacklist", group_list="")
    assert (await panel._save_config({"media":{"disabled_platforms":["快手"],
                                             "video_visual_provider_id":"demo","access_mode":"blacklist"}}))["saved"]
    assert panel.services.config.access_mode == "blacklist" and panel.services.config.group_list == ("111",)
    assert panel.services.config.disabled_platforms == ("kuaishou",)
    assert panel.services.config.video_visual_provider_id == "demo"
    raw["discussion"]["disabled_platforms"] = []
    raw["general"]["video_visual_provider_id"] = ""
    raw["access"]["group_list"] = ""
    reset = PluginConfig.from_mapping(raw)
    assert not reset.video_visual_provider_id and not reset.disabled_platforms and not reset.group_list


def test_tieba_panel_hides_legacy_names_and_duplicate_fields():
    from types import SimpleNamespace as NS
    from astrbot_plugin_media_surf.media.tieba_dive.webui import WebUI

    dive = NS(store=NS(credentials={}))
    ui = WebUI(NS(config={"OWNER_TIEBA_NAME": "旧昵称", "OWNER_TIEBA_UID": "123", "BARS": ["示例"]}))
    result = ui.config_data(dive)
    assert "旧昵称" not in str(result)
    assert result["OWNER_TIEBA_UID"] == "***"
    assert result["BARS"] == ["示例"] and {"bars", "provider_id"}.isdisjoint(result)
