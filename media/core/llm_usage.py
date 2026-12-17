"""Usage from plugin-owned model calls, outside the host conversation runner."""

import json
import logging
import time
from collections.abc import Mapping
from datetime import datetime
from pathlib import Path


logger = logging.getLogger(__name__)


def _get(value, key):
    return value.get(key) if isinstance(value, Mapping) else getattr(value, key, None)


def _count(value, *keys):
    for key in keys:
        item = _get(value, key)
        if type(item) is int and item >= 0:
            return item
    return None


def _usage_counts(response):
    raw = _get(response, "raw_completion")
    raw_usage = _get(raw, "usage")
    usage = _get(response, "usage")
    for source in (raw_usage, usage):
        total = _count(source, "prompt_tokens", "input_tokens")
        output = _count(source, "completion_tokens", "output_tokens")
        if total is None or output is None:
            continue
        cached = _count(_get(source, "prompt_tokens_details"), "cached_tokens")
        if cached is None:
            cached = _count(_get(source, "input_tokens_details"), "cached_tokens")
        if cached is None:
            cached = _count(source, "cached_tokens", "prompt_cache_hit_tokens", "cache_read_input_tokens")
            cache_read = _count(source, "cache_read_input_tokens")
            cache_write = _count(source, "cache_creation_input_tokens")
            if cache_read is not None or cache_write is not None:
                total += (cache_read or 0) + (cache_write or 0)
        if cached is None:
            cached = _count(usage, "input_cached") or 0
        reasoning = _count(_get(source, "completion_tokens_details"), "reasoning_tokens")
        if reasoning is None:
            reasoning = _count(_get(source, "output_tokens_details"), "reasoning_tokens")
        if reasoning is None:
            reasoning = _count(source, "reasoning_tokens")
        cached = min(total, cached)
        return total - cached, cached, output, reasoning

    metadata = _get(raw, "usage_metadata")
    total = _count(metadata, "prompt_token_count")
    output = _count(metadata, "candidates_token_count")
    if total is not None and output is not None:
        cached = min(total, _count(metadata, "cached_content_token_count") or 0)
        return total - cached, cached, output, _count(metadata, "thoughts_token_count")

    other = _count(usage, "input_other")
    cached = _count(usage, "input_cached")
    output = _count(usage, "output")
    if other is None or cached is None or output is None:
        return None
    # Some providers synthesize an all-zero TokenUsage when raw usage was absent.
    if not (other or cached or output):
        return None
    reasoning = _count(usage, "reasoning_tokens")
    return other, cached, output, reasoning


def record_usage(purpose, response, *, provider=None, model="", directory=None):
    """Append one response to the legacy JSONL format. Missing counts stay unknown."""
    try:
        counts = _usage_counts(response)
        missing = counts is None
        if missing:
            if purpose not in {"NATIVE_VIDEO_API", "DECISION_API", "VIDEO_ACK"}:
                return
            counts = (0, 0, 0, None)
        raw = _get(response, "raw_completion")
        model = (_get(raw, "model") or _get(raw, "model_version") or _get(response, "model") or model)
        getter = getattr(provider, "get_model", None)
        if not model and callable(getter):
            model = getter()
        if directory is None:
            from astrbot.api.star import StarTools

            directory = StarTools.get_data_dir("astrbot_plugin_media_surf")
        other, cached, output, reasoning = counts
        now = time.time()
        entry = {
            "ts": round(now, 3), "day": datetime.fromtimestamp(now).date().isoformat(),
            "purpose": purpose, "model": str(model or "")[:128],
            "in": other, "cached_in": cached, "total_in": other + cached,
            "out": output, "reasoning_tokens": reasoning, "media_cached": False,
        }
        if purpose == "DECISION_API":
            label = _get(response, "decision_purpose")
            if label in {"BILI_EARLY", "BILI_PREFILTER", "DOUYIN_PREFILTER", "BILI_AUDIT", "BILI_REPLY", "BILI_PM",
                         "TIEBA_DECISION", "HOT_DECISION", "RECENT_SHARE_DECISION"}:
                entry["decision_purpose"] = label
        if missing:
            entry.update(usage_unknown=True, **{k: None for k in ("in", "out", "cached_in", "total_in")})
        with (Path(directory) / "usage_log.jsonl").open("a", encoding="utf-8") as ledger:
            ledger.write(json.dumps(entry, ensure_ascii=False) + "\n")
    except Exception as error:
        logger.warning("Media usage append failed (%s)", type(error).__name__)
