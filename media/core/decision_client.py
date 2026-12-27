"""Small Decisions REST adapter. None means callers must use their text route."""
import asyncio
import base64
import json
from astrbot.api import logger
import os
import threading
import time
from urllib.parse import urlsplit, urlunsplit
from pathlib import Path
from weakref import WeakKeyDictionary

import httpx

from .config import host_config
from .llm_usage import record_usage

_SSL_CTX = None
_ssl_lock = threading.Lock()
_clients_lock = threading.Lock()
_clients: WeakKeyDictionary = WeakKeyDictionary()


def _init_ssl_context():
    global _SSL_CTX
    with _ssl_lock:
        if _SSL_CTX is None:
            _SSL_CTX = httpx.create_ssl_context(trust_env=False)
        return _SSL_CTX


async def ssl_context():
    if _SSL_CTX is None:
        return await asyncio.to_thread(_init_ssl_context)
    return _SSL_CTX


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
        source = next(iter(_providers(source, "")), {})
    keys = source.get("key") or ()
    if isinstance(keys, str):
        return keys.strip()
    if not isinstance(keys, (list, tuple)):
        return ""
    return next((k.strip() for k in keys if isinstance(k, str) and k.strip()), "")


def _providers(context, selected):
    env = [os.getenv(name) for name in ("GEMINI_API_KEY", "GOOGLE_API_KEY")]
    config = host_config(context)
    if not config.get("provider_sources") and not config.get("provider"):
        try:
            from astrbot.core.utils.astrbot_path import get_astrbot_data_path
            config = json.loads((Path(get_astrbot_data_path()) / "cmd_config.json").read_text("utf-8-sig"))
        except (ImportError, OSError, ValueError, TypeError):
            config = {}

    def enabled(row):
        return row.get("enable", row.get("enabled", True)) in (True, "true", "1")

    providers = [p for p in config.get("provider") or () if isinstance(p, dict)]
    preferred, others = [], []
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
            preferred.append(source)
        else:
            others.append(source)
    unique = {}
    for source in [*preferred, *others, *({"key": k} for k in env if k)]:
        if key := _key(source):
            unique.setdefault(key, source)
    return list(unique.values())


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


async def _get_client(proxy_url):
    verify = await ssl_context()
    loop = asyncio.get_running_loop()
    key = proxy_url or ""
    with _clients_lock:
        pool = _clients.setdefault(loop, {})
        client = pool.get(key)
        if client is None or client.is_closed:
            proxy_arg = proxy_url or None
            if proxy_arg and proxy_arg.lower().startswith(("socks5://", "socks5h://")):
                from ..daily_brief_web import _SocksProxy
                proxy_arg = _SocksProxy(proxy_arg)
            client = pool[key] = httpx.AsyncClient(
                proxy=proxy_arg, timeout=7, trust_env=False, verify=verify, follow_redirects=False,
                limits=httpx.Limits(max_connections=8, max_keepalive_connections=4, keepalive_expiry=60.0),
            )
    return client


async def _close_pool(clients):
    open_clients = [client for client in clients if not client.is_closed]
    if not open_clients:
        return
    results = await asyncio.gather(*(client.aclose() for client in open_clients), return_exceptions=True)
    for res in results:
        if isinstance(res, Exception):
            logger.warning("DECISION_API client close failed (%s)", type(res).__name__)
        elif isinstance(res, BaseException):
            raise res


async def close_decision_clients():
    try:
        current_loop = asyncio.get_running_loop()
    except RuntimeError:
        current_loop = None
    with _clients_lock:
        entries = list(_clients.items())
        _clients.clear()
    for owner_loop, pool in entries:
        open_clients = [client for client in pool.values() if not client.is_closed]
        if not open_clients:
            continue
        if owner_loop is current_loop:
            await _close_pool(open_clients)
        elif not owner_loop.is_closed() and owner_loop.is_running():
            try:
                fut = asyncio.run_coroutine_threadsafe(_close_pool(open_clients), owner_loop)
                await asyncio.wait_for(asyncio.wrap_future(fut), timeout=5.0)
            except RuntimeError:
                await _close_pool(open_clients)
            except Exception as exc:
                logger.warning("DECISION_API cross-loop client close failed (%s)", type(exc).__name__)
        else:
            await _close_pool(open_clients)


aclose = close_decision_clients


async def _request(source, proxy, model, content, questions):
    from ..daily_brief_web import fallback_proxy
    key = _key(source)
    endpoint = _endpoint(source.get("api_base"))
    host = urlsplit(endpoint).hostname
    auth = {"x-goog-api-key": key} if host.endswith(".googleapis.com") else {"Authorization": "Bearer " + key}
    proxy_url = fallback_proxy(source.get("proxy") or proxy)
    client = await _get_client(proxy_url)
    response = await client.post(
        endpoint, headers={**auth, "Content-Type": "application/json"},
        json={"model": model, "input": content, "questions": questions},
    )
    if response.status_code != 200:
        raise ValueError("decision request failed")
    return response.json()


async def decide(context, settings, proxy, text, questions, *, jpeg=None, purpose=""):
    if not settings.get("enable_decision_model", True):
        return None
    model = str(settings.get("decision_model") or "").strip()
    if not model:
        return None
    degraded = False
    try:
        async with asyncio.timeout(14):
            sources = await asyncio.to_thread(_providers, context, settings.get("decision_provider_id"))
            if not sources:
                global _warn_after
                now = time.monotonic()
                if now >= _warn_after:
                    _warn_after = now + 300
                    logger.warning("DECISION_API no enabled Gemini provider with a usable key; using text fallback")
                return None
            content = text
            if jpeg:
                content = [{"type": "text", "text": text},
                           {"type": "image", "data": base64.b64encode(jpeg).decode("ascii"),
                            "mime_type": "image/jpeg", "resolution": "low"}]
            for index, source in enumerate(sources):
                try:
                    async with asyncio.timeout(7):
                        data = await _request(source, proxy, model, content, questions)
                    break
                except Exception:
                    if index == 0:
                        degraded = True
                        logger.warning("DECISION_API request failed; falling back")
            else:
                return None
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
                    logger.warning("DECISION_API %s HTTP %d", type(exc).__name__, 200)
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
        if degraded:
            return None
        status = getattr(getattr(exc, "response", None), "status_code", None)
        logger.warning("DECISION_API %s HTTP %s", type(exc).__name__, status if type(status) is int else "-")
        return None
