"""Small Decisions REST adapter. None means callers must use their text route."""
import asyncio
import base64
import json
import logging
import os
from pathlib import Path

import httpx

from .config import host_config
from .llm_usage import record_usage

logger = logging.getLogger(__name__)
LEVELS = ["很差", "较差", "普通", "出色", "极佳"]


def quality_score(level):
    """Decisions uses five ordered bands. Keep ordinary material below sharing thresholds."""
    return (1, 3, 5, 8, 10)[level - 1] if type(level) is int and 1 <= level <= 5 else None


def share_threshold(settings):
    try:
        score = float(settings.get("share_min_score", 7.5))
        if 0 <= score <= 10:
            return score
    except (TypeError, ValueError, OverflowError):
        pass
    return 7.5


ENDPOINT = "https://generativelanguage.googleapis.com/v1beta/decisions"


def _key(context):
    for name in ("GEMINI_API_KEY", "GOOGLE_API_KEY"):
        if value := os.getenv(name, "").strip():
            return value
    config = host_config(context)
    if not config.get("provider_sources") and not config.get("provider"):
        from astrbot.core.utils.astrbot_path import get_astrbot_data_path
        config = json.loads((Path(get_astrbot_data_path()) / "cmd_config.json").read_text("utf-8-sig"))
    providers = [p for p in config.get("provider", ()) if isinstance(p, dict)]
    def enabled(row):
        return row.get("enable", row.get("enabled", True)) in (True, "true", "1")

    for source in [*config.get("provider_sources", ()), *providers]:
        if not isinstance(source, dict) or source.get("type") != "google_gemini" or not enabled(source):
            continue
        refs = [p for p in providers if source.get("id") and (p.get("provider_source_id") or p.get("source_id")) == source["id"]]
        if refs and not any(enabled(p) for p in refs):
            continue
        keys = source.get("key") or ()
        for key in ([keys] if isinstance(keys, str) else keys):
            if isinstance(key, str) and key.strip():
                return key.strip()
    return ""


def _answer(question, result):
    kind = question["type"]
    value = result.get(kind) if isinstance(result, dict) else result
    if kind == "score" and type(value) is int and 0 <= value < len(question["criteria"]):
        return value + 1
    if kind == "choice" and isinstance(value, str) and value in question["criteria"]:
        return value
    if kind == "noul":
        if isinstance(result, dict) and "probability" in result:
            probability = result["probability"]
            if type(probability) not in (float, int) or not 0 <= probability <= 1:
                raise ValueError("invalid probability")
        if isinstance(result, dict) and value is None:
            value = result.get("value", result.get("probability"))
        if isinstance(value, bool):
            return value
        if isinstance(value, (float, int)) and 0 <= value <= 1:
            return value >= 0.5
        if isinstance(value, str) and value.lower() in ("true", "false", "yes", "no"):
            return value.lower() in ("true", "yes")
    raise ValueError("invalid decision")


async def decide(context, settings, proxy, text, questions, *, jpeg=None, purpose=""):
    if not settings.get("enable_decision_model", True):
        return None
    try:
        from ..daily_brief_web import _SocksProxy, fallback_proxy
        async with asyncio.timeout(12):
            key = await asyncio.to_thread(_key, context)
            if not key:
                return None
            model = settings.get("decision_model") or "gemini-decision-2"
            content = text
            if jpeg:
                content = [{"type": "text", "text": text},
                           {"type": "image", "data": base64.b64encode(jpeg).decode("ascii"),
                            "mime_type": "image/jpeg", "resolution": "low"}]
            proxy = fallback_proxy(proxy)
            if proxy and proxy.lower().startswith(("socks5://", "socks5h://")):
                proxy = _SocksProxy(proxy)
            async with httpx.AsyncClient(proxy=proxy, timeout=9, trust_env=False,
                                         follow_redirects=False) as client:
                response = await client.post(
                    ENDPOINT, headers={"x-goog-api-key": key, "Content-Type": "application/json"},
                    json={"model": model, "input": content, "questions": questions},
                )
                response.raise_for_status()
                data = response.json()
            usage = data.get("usage") if isinstance(data.get("usage"), dict) else {}
            count = usage.get("total_input_tokens", usage.get("input_tokens"))
            record_usage("DECISION_API", {"decision_purpose": purpose, "usage": {
                "input_tokens": count, "output_tokens": usage.get("total_output_tokens", usage.get("output_tokens", 0)),
            }}, model=model)
            answers = data.get("answers") or data.get("results") or data.get("output") or {}
            result, probabilities = {}, {}
            for key, question in questions.items():
                try:
                    raw = answers[key]
                    result[key] = _answer(question, raw)
                except (KeyError, TypeError, ValueError) as exc:
                    logger.warning("DECISION_API %s HTTP %d", type(exc).__name__, response.status_code)
                    continue
                if question["type"] == "choice" and isinstance(raw, dict):
                    values = raw.get("probabilities")
                    if isinstance(values, dict):
                        probabilities[key] = {k: p for k, p in values.items() if k in question["criteria"]
                                              and type(p) in (int, float) and 0 <= p <= 1}
                elif question["type"] == "noul":
                    p = raw.get("probability", raw.get("noul", raw.get("value"))) if isinstance(raw, dict) else raw
                    if type(p) in (int, float) and 0 <= p <= 1:
                        probabilities[key] = p
            if probabilities:
                result["probabilities"] = probabilities
            return result or None
    except Exception as exc:
        status = getattr(getattr(exc, "response", None), "status_code", None)
        logger.warning("DECISION_API %s HTTP %s", type(exc).__name__, status if type(status) is int else "-")
        return None
