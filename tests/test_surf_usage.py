import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from astrbot.api.star import StarTools
from astrbot_plugin_media_surf.media import video_routes
from astrbot_plugin_media_surf.media.bili_surf.integrations import generate
from astrbot_plugin_media_surf.media.bili_surf.service import BiliSurf
from astrbot_plugin_media_surf.media.core import llm_client, llm_usage
from astrbot_plugin_media_surf.media.tieba_dive import jobs
from astrbot_plugin_media_surf.media.tools.vision_url import describe_image


IMAGE = "data:image/jpeg;base64,dGVzdA=="
OPENAI_USAGE = {
    "prompt_tokens": 100,
    "prompt_tokens_details": {"cached_tokens": 60},
    "completion_tokens": 20,
    "completion_tokens_details": {"reasoning_tokens": 11},
}


def read_ledger(path):
    return [json.loads(line) for line in (path / "usage_log.jsonl").read_text(encoding="utf-8").splitlines()]


def completion(text="ok"):
    usage = SimpleNamespace(
        prompt_tokens=100, completion_tokens=20,
        prompt_tokens_details=SimpleNamespace(cached_tokens=60),
        completion_tokens_details=SimpleNamespace(reasoning_tokens=11),
    )
    return SimpleNamespace(
        model="fixture-model", usage=usage,
        choices=[SimpleNamespace(message=SimpleNamespace(content=text))],
    )


@pytest.fixture
def gateway(tmp_path, monkeypatch):
    monkeypatch.setattr(llm_client, "CODEX_PORT", 18080)
    monkeypatch.setattr(StarTools, "get_data_dir", lambda plugin: tmp_path)
    create = AsyncMock(return_value=completion())
    provider = SimpleNamespace(
        client=SimpleNamespace(
            base_url=f"http://127.0.0.1:{llm_client.CODEX_PORT}/v1",
            chat=SimpleNamespace(completions=SimpleNamespace(create=create)),
        ),
        provider_config={"type": "openai_chat_completion", "custom_extra_body": {"service_tier": "ultrafast"}},
        get_id=lambda: "local-slot",
        get_model=lambda: "fixture-model",
        text_chat=AsyncMock(side_effect=AssertionError("legacy provider path")),
    )

    def select(key):
        assert key == "local-slot"
        return provider

    return SimpleNamespace(get_provider_by_id=select, get_using_provider=lambda: provider), create


def assert_surf_request(request, effort, *, service_tier="default", codex_lane="surf"):
    assert request["model"] == "fixture-model"
    expected = {"service_tier": service_tier, "reasoning_effort": effort}
    if codex_lane is not None:
        expected["codex_lane"] = codex_lane
    assert request["extra_body"] == expected


@pytest.mark.parametrize("purpose", ["BILI_SEARCH", "BILI_PREFILTER", "BILI_WATCH"])
def test_bili_usage_and_route(gateway, tmp_path, purpose):
    context, create = gateway
    settings = {"provider_id": "local-slot", "search_provider_id": "local-slot",
                "service_tier": "ultrafast", "reasoning_effort": "low", "extra_prompt": ""}
    assert asyncio.run(generate(context, settings, "prompt", purpose=purpose)) == "ok"
    create.assert_awaited_once()
    assert_surf_request(create.call_args.kwargs, "low")
    row, = read_ledger(tmp_path)
    assert row["purpose"] == purpose
    assert row["model"] == "fixture-model"
    assert tuple(row[k] for k in ("in", "cached_in", "total_in", "out", "reasoning_tokens")) == (40, 60, 100, 20, 11)


@pytest.mark.parametrize("model_text", ["", "[1]", '{"queries":[]}'])
def test_bili_discovery_handles_bad_answer(gateway, model_text):
    context, create = gateway
    create.return_value = completion(model_text)
    surf = SimpleNamespace(
        settings={"extra_prompt": ""},
        context=context,
        _chat_topics=AsyncMock(return_value=[]),
        db=SimpleNamespace(get=lambda *args: [], set=lambda *args: None),
    )
    surf.ask = BiliSurf.ask.__get__(surf)

    async def safe_read(call, default):
        return await call

    surf.safe_read = safe_read
    settings = dict(source_rcmd=False, source_following=False, source_popular=False,
                    source_search=True, favorite_folder_id="", special_follow_uids=[],
                    prefer_tags=[], avoid_tags=[], explore_seeds=[])
    assert asyncio.run(BiliSurf._discover(surf, settings)) == []


def test_tieba_vision_uses_configured_slot_and_keeps_existing_ledger(gateway, tmp_path, monkeypatch):
    context, create = gateway
    monkeypatch.setattr(jobs, "fetch_images", AsyncMock(return_value=[IMAGE]))
    previous = {"day": "2026-12-07", "purpose": "DIGEST", "model": "local-slot", "in": 1}
    (tmp_path / "usage_log.jsonl").write_text(json.dumps(previous) + "\n", encoding="utf-8")
    store = SimpleNamespace(path=tmp_path / "tieba_dive.sqlite3",
                            count=lambda *args: 0, reserve_model=lambda *args: True)
    dive = SimpleNamespace(context=context, store=store,
                           config={"PROVIDER_ID": "local-slot", "REASONING_EFFORT": "low"})
    assert asyncio.run(jobs.Dive.model(dive, "prompt", "system", "RECALL_VISION", image_urls=["source"])) == "ok"
    assert_surf_request(create.call_args.kwargs, "low", service_tier="priority", codex_lane=None)
    assert create.call_args.kwargs["messages"][1]["content"][1]["image_url"]["url"] == IMAGE
    old, new = read_ledger(tmp_path)
    assert old == previous
    assert (new["purpose"], new["model"], new["reasoning_tokens"]) == ("RECALL_VISION", "fixture-model", 11)


def test_bili_storyboard_uses_surf_route(gateway, tmp_path, monkeypatch):
    context, create = gateway
    frame = tmp_path / "frame.jpg"
    frame.write_bytes(b"frame")
    monkeypatch.setattr(video_routes, "storyboard", AsyncMock(return_value=frame))
    monkeypatch.setattr(video_routes, "image_data_url", lambda data: IMAGE)
    pipeline = video_routes.VideoPipeline(context)
    result = asyncio.run(pipeline._analyze(frame, tmp_path, umo="", question="", offset=0, dense=False,
                                           allow_audio=False, allow_visual=True, probe=None, peaks=(),
                                           frame_limit=4, surf=True))
    assert result["text"] == "ok"
    assert_surf_request(create.call_args.kwargs, "low", service_tier="priority", codex_lane=None)
    assert read_ledger(tmp_path)[0]["purpose"] == "MEDIA_STORYBOARD"


def test_host_provider_preserves_cached_and_reasoning_once(gateway, tmp_path):
    context, create = gateway
    provider = context.get_provider_by_id("local-slot")
    provider.client = None
    provider.text_chat.side_effect = None
    provider.text_chat.return_value = SimpleNamespace(
        completion_text="description",
        usage=SimpleNamespace(input_other=40, input_cached=60, output=20),
        raw_completion={"model": "served-model", "usage": OPENAI_USAGE},
    )
    assert asyncio.run(describe_image(provider, b"image", "image/jpeg", "prompt")) == "description"
    create.assert_not_awaited()
    row, = read_ledger(tmp_path)
    assert row["purpose"] == "MEDIA_IMAGE_URL"
    assert row["model"] == "served-model"
    assert tuple(row[k] for k in ("in", "cached_in", "total_in", "out", "reasoning_tokens")) == (40, 60, 100, 20, 11)


def test_provider_normalized_only_and_no_reasoning(tmp_path):
    response = SimpleNamespace(usage=SimpleNamespace(input_other=7, input_cached=3, output=2))
    llm_usage.record_usage("MEDIA_VIDEO_COVER", response, model="configured-model", directory=tmp_path)
    row, = read_ledger(tmp_path)
    assert (row["model"], row["total_in"], row["out"], row["reasoning_tokens"]) == ("configured-model", 10, 2, None)


def test_malformed_response_and_failed_ledger_do_not_break_call(gateway, tmp_path):
    context, create = gateway
    provider = context.get_provider_by_id("local-slot")
    create.return_value = SimpleNamespace(choices=42, usage={"prompt_tokens": "bad"})
    assert asyncio.run(llm_client.codex_chat(provider, "prompt", purpose="BILI_SEARCH")) == ""
    assert not (tmp_path / "usage_log.jsonl").exists()

    create.return_value = completion()
    (tmp_path / "usage_log.jsonl").mkdir()
    assert asyncio.run(llm_client.codex_chat(provider, "prompt", purpose="BILI_SEARCH")) == "ok"
