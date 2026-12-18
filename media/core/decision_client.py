"""Small Decisions REST adapter. None means callers must use their text route."""
import asyncio
import base64
import json
import logging
import os
import time
from pathlib import Path
from urllib.parse import urlsplit, urlunsplit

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


_warn_after = 0.0


def _endpoint(base):
    if not base or not base.strip():
        return ENDPOINT
    url = urlsplit(base.strip())
    if url.scheme not in ("http", "https") or not url.hostname:
        raise ValueError("invalid decision endpoint")
    path = url.path.rstrip("/")
    if not path.endswith("/decisions"):
        path = path.removesuffix("/v1beta").removesuffix("/v1") + "/v1beta/decisions"
    return urlunsplit((url.scheme, url.netloc, path, url.query, ""))


def _key(source):
    if not isinstance(source, dict):
        source = _provider(source, "")
    keys = source.get("key") or ()
    if isinstance(keys, str):
        return keys.strip()
    if not isinstance(keys, (list, tuple)):
        return ""
    return next((k.strip() for k in keys if isinstance(k, str) and k.strip()), "")


def _provider(context, selected):
    env = [os.getenv(name) for name in ("GEMINI_API_KEY", "GOOGLE_API_KEY")]
    default = {"key": env}
    if not selected and _key(default):
        return default
    config = host_config(context)
    if not config.get("provider_sources") and not config.get("provider"):
        try:
            from astrbot.core.utils.astrbot_path import get_astrbot_data_path
            directory = get_astrbot_data_path()
            if not directory:
                return default
            config = json.loads((Path(directory) / "cmd_config.json").read_text("utf-8-sig"))
            if not isinstance(config, dict):
                return default
        except (ImportError, OSError, ValueError, TypeError, RuntimeError):
            return default

    def enabled(row):
        return row.get("enable", row.get("enabled", True)) in (True, "true", "1")

    providers = [p for p in config.get("provider") or () if isinstance(p, dict)]
    fallback = default
    for source in [*(config.get("provider_sources") or ()), *providers]:
        if not isinstance(source, dict) or not enabled(source):
            continue
        kind = str(source.get("type")).lower()
        if "googlegenai" not in kind and not ("google" in kind and "gemini" in kind):
            continue
        refs = [p for p in providers if source.get("id") and (p.get("provider_source_id") or p.get("source_id")) == source["id"]]
        if (refs and not any(map(enabled, refs))) or not _key(source):
            continue
        if selected and (selected == source.get("id") or any(enabled(p) and p.get("id") == selected for p in refs)):
            return source
        if not _key(fallback):
            fallback = source
    return fallback


def _answer(question, result):
    kind = question["type"]
    value = result.get(kind) if isinstance(result, dict) else result
    if kind == "score" and type(value) in (int, float) and 0 <= value <= len(question["criteria"]) - 1:
        # The API returns the probability-weighted zero-based band index.
        return int(value + 0.5) + 1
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
            source = await asyncio.to_thread(_provider, context, settings.get("decision_provider_id"))
            key = _key(source)
            if not key:
                global _warn_after
                now = time.monotonic()
                if now >= _warn_after:
                    _warn_after = now + 300
                    logger.warning("DECISION_API no enabled Gemini provider with a usable key; using text fallback")
                return None
            endpoint = _endpoint(source.get("api_base"))
            host = urlsplit(endpoint).hostname
            auth = {"x-goog-api-key": key} if host.endswith(".googleapis.com") else {"Authorization": "Bearer " + key}
            model = settings.get("decision_model") or "gemini-decision-2"
            content = text
            if jpeg:
                content = [{"type": "text", "text": text},
                           {"type": "image", "data": base64.b64encode(jpeg).decode("ascii"),
                            "mime_type": "image/jpeg", "resolution": "low"}]
            proxy = fallback_proxy(source.get("proxy") or proxy)
            if proxy and proxy.lower().startswith(("socks5://", "socks5h://")):
                proxy = _SocksProxy(proxy)
            async with httpx.AsyncClient(proxy=proxy, timeout=9, trust_env=False,
                                         follow_redirects=False) as client:
                response = await client.post(
                    endpoint, headers={**auth, "Content-Type": "application/json"},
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
