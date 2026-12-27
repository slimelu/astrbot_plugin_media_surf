"""Offline two-bubble share contracts."""
import asyncio
from datetime import datetime
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, Mock

import pytest

from astrbot_plugin_media_surf.media import hot_topics as hot
from astrbot_plugin_media_surf.media.bili_surf import service as bili
from astrbot_plugin_media_surf.media.core import host_bridge as host
from astrbot_plugin_media_surf.media.core.share_gate import ShareGate
from astrbot_plugin_media_surf.media.tieba_dive import jobs

pytestmark = pytest.mark.asyncio
WX = "wechat:FriendMessage:42"
URL = "https://example.org/story"


@pytest.fixture
def gate(tmp_path, monkeypatch):
    ctx = NS(send_message=AsyncMock(side_effect=[True, False]))
    monkeypatch.setattr(host, "private_api", AsyncMock(return_value=None))
    monkeypatch.setattr(host, "_reality_receipt_scope", AsyncMock(return_value=None))
    monkeypatch.setattr(host.asyncio, "sleep", AsyncMock())
    result = ShareGate(ctx, tmp_path, lambda: ("", WX), {"route_mode": "wechat_only"},
                       clock=lambda: datetime(2026, 1, 1, 12).timestamp())
    result._eligible = AsyncMock(return_value=(WX, [], False, {}))
    result.preview = AsyncMock(return_value=(WX, []))
    return result


@pytest.mark.parametrize("channel,separator", [("wechat", "。"), ("wechat", "\n"), ("wechat", ""),
                                                ("qq", "。")])
async def test_intro(gate, channel, separator):
    body = "甲" * 200 + separator + "乙" * 100
    receipt = {}
    confirm = Mock()
    assert await host.send_share_two_part(gate.context, channel + ":FriendMessage:42",
        URL + " " + body, URL, "share", confirm, receipt=receipt) is True
    expected = body if channel == "qq" else (body[:201].rstrip() if separator else body[:220])
    assert receipt == {"text": expected, "url_sent": False}
    assert [call.args[1].chain[0].text for call in gate.context.send_message.await_args_list] == [expected, URL]
    confirm.assert_called_once()


@pytest.mark.parametrize("native", [False, True])
async def test_timeout_reservation_prevents_replay(gate, native, monkeypatch):
    assert host.SHARE_SEND_TIMEOUT == 45.0
    monkeypatch.setattr(host, "SHARE_SEND_TIMEOUT", 0.01)

    async def block(*args, **kwargs):
        await asyncio.Event().wait()
    sender = AsyncMock(side_effect=block)
    if native:
        host.private_api.return_value = NS(send_reality_touch_chat=sender)
    else:
        gate.context.send_message = sender
    for _ in range(2):
        assert not await asyncio.wait_for(gate.send("bili", "title", URL, "", "body", "once"), 1)
    sender.assert_awaited_once()
    if native:
        gate.context.send_message.assert_not_awaited()


@pytest.mark.parametrize("success", [False, True])
async def test_bili_payload(gate, monkeypatch, success):
    gate.context.send_message.side_effect = [True, success]
    monkeypatch.setattr(bili, "render", lambda *a, **kw: "prompt")
    worker = NS(_account_hash=lambda: "account", _closing=False, _can_share=lambda *a: True,
                settings=dict(enabled=True, share_enabled=True, share_daily_limit=2,
                              blocked_uids=[], share_min_score=7), db=Mock(), ask=AsyncMock(return_value="body"))
    row = dict(bvid="BV1xx411c7mD", title="title", score=9, objective_fact="fact",
               my_reaction="reaction", evidence_level=next(iter(bili.EVIDENCE_CN)))
    await bili.BiliSurf._share(worker, gate, row)
    payload = worker.db.add_action.call_args.kwargs["payload"]
    assert payload == {"text": "body", "url": "https://www.bilibili.com/video/" + row["bvid"] if success else ""}


async def test_forum_no_link_memory(gate, monkeypatch):
    monkeypatch.setattr(jobs, "remember", AsyncMock())
    dive = jobs.Dive.__new__(jobs.Dive)
    dive.share_gate = gate
    dive.access, dive.context, dive.config = {}, NS(), {}
    dive.permits = lambda *a: True
    dive.store = Mock(credentials={}, count=Mock(return_value=0), has_claimed=Mock(return_value=False))
    dive.recommendation_allowed = AsyncMock(return_value=True)
    dive.rules_material = lambda bar: ""
    dive.model = AsyncMock(return_value="这条讨论很有意思")
    await dive.maybe_recommend("测试", dict(tid="1", title="测试", bar="测试"),
                               screening={"recommend": True, "quality": 4}, digest_saved=True)
    assert gate.context.send_message.await_count == 2
    dive.store.increment.assert_called_once()
    dive.store.mark_owner_recommended.assert_not_called()
    jobs.remember.assert_not_awaited()


async def test_hot_not_shared_without_url(gate, monkeypatch, tmp_path):
    brief = hot.HotTopics(NS(), gate, tmp_path, lambda: "", settings=dict(enabled=True, share_enabled=True))
    brief._window = lambda: 1
    brief._detail = AsyncMock(return_value="detail")
    brief._connect = Mock()
    monkeypatch.setattr(hot, "_hot_chat", AsyncMock(return_value="body"))
    monkeypatch.setattr(hot, "with_private_persona", AsyncMock(return_value="persona"))
    row = dict(day="today", item_id=1, title="news", original_title="news", note="summary",
               shared=False, score=9, url=URL, source="demo")
    await brief._share(1, [], {"1": row}, {"candidate_id": "1"}, [])
    assert gate.context.send_message.await_count == 2
    brief._connect.assert_not_called()


async def test_card_unknown_does_not_fall_back_or_confirm(gate):
    bot = NS(_wsr_api_clients={"18": object()}, call_action=AsyncMock(side_effect=[
        {"app": "demo", "meta": {"item": "demo"}}, TimeoutError(),
    ]))
    adapter = NS(meta=lambda: NS(id="qq", name="aiocqhttp"), get_client=lambda: bot)
    gate.context.get_platform_inst = lambda _: adapter
    receipt = {}
    assert await host.send_share_two_part(
        gate.context, "qq:FriendMessage:42", "body", URL, "key", Mock(),
        card=("bili", "title", "author", URL), receipt=receipt,
    ) is True
    assert receipt == {"text": "body", "url_sent": False}
    assert bot.call_action.await_count == 2
    gate.context.send_message.assert_awaited_once()
