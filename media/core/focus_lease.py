"""Process-wide single-focus lease shared across AstrBot plugins via the running event loop."""

from __future__ import annotations

import asyncio, hashlib, random, re, time, unicodedata, uuid
from datetime import datetime
from typing import Any

try:
    from astrbot.api import logger as _logger
except Exception:
    _logger = None

_SLOT_KEY = "_astrbot_focus_lease_v1"
_DAILY_INTEREST_POOL = ("bili_surf", "douyin_surf", "xhs_surf", "tieba_dive", "novel_read")
_SPARK_CAP = 5
_SPARK_TTL = 12 * 3600.0
_SPARK_EDGE = " \t\r\n\"'“”‘’「」『』《》【】()（）·。，,！!？?、~～:：;；#"
_SPARK_BAD = re.compile(
    r"https?://|[@＠<>|\x00-\x1f]|\d{6,}|密码|验证码|身份证|手机号|微信号|vx|qq|私聊|"
    r"cookie|token|secret|api[_-]?key|广告|推广|领券|下单|测试|^(?:无|没有|暂无|跳过|none|null|skip)$",
    re.I,
)
_IDLE = {
    "busy": False, "owner": "", "label": "", "remaining_sec": 0.0,
    "last_owner": "", "recent_owners": [], "rest_remaining_sec": 0.0,
}


def daily_interest(*, day: str | None = None) -> str:
    """Deterministically pick one mild daily preferred surfing direction (never starves others)."""
    key = str(day or datetime.now().astimezone().date().isoformat())
    idx = hashlib.sha256(f"focus_interest:{key}".encode("utf-8")).digest()[0]
    return _DAILY_INTEREST_POOL[idx % len(_DAILY_INTEREST_POOL)]


def _slot(*, create: bool = True) -> dict[str, Any] | None:
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        return None
    state = vars(loop).get(_SLOT_KEY)
    if state is None:
        if not create:
            return None
        state = vars(loop).setdefault(_SLOT_KEY, {})
    state.setdefault("lock", asyncio.Lock())
    for k, v in (("active", None), ("last_owner", ""), ("last_ended_at", 0.0), ("rest_until", 0.0)):
        state.setdefault(k, v)
    state.setdefault("recent_owners", [])
    state.setdefault("sparks", [])
    return state


def _now(now: float | None) -> float:
    return time.monotonic() if now is None else float(now)


def _recent_owners(state: dict[str, Any]) -> list[str]:
    recent = [o for o in (state.get("recent_owners") or ()) if isinstance(o, str) and o]
    if not recent and state.get("last_owner"):
        recent = [str(state["last_owner"])]
    return recent[-2:]


def _clean_spark(keyword: str) -> str:
    if not isinstance(keyword, str):
        return ""
    text = "".join(c for c in keyword if not 0xD800 <= ord(c) <= 0xDFFF)
    text = unicodedata.normalize("NFKC", text)
    text = "".join(
        c for c in text
        if unicodedata.category(c) not in {"Cf", "Cc", "Cs", "Co", "Cn"}
    )
    text = " ".join(text.split()).strip(_SPARK_EDGE)
    if not 2 <= len(text) <= 12 or _SPARK_BAD.search(text):
        return ""
    if len(re.findall(r"[\u3400-\u9fffA-Za-z]", text)) < 2:
        return ""
    return text


def _prune_sparks(state: dict[str, Any], ts: float) -> list[dict[str, Any]]:
    sparks = [
        item for item in (state.get("sparks") or ())
        if isinstance(item, dict) and item.get("keyword") and 0.0 <= ts - float(item.get("ts", 0.0)) < _SPARK_TTL
    ][-_SPARK_CAP:]
    state["sparks"] = sparks
    return sparks


def emit_spark(keyword: str, from_source: str, *, now: float | None = None) -> bool:
    """Publish a clean 2-12 char cross-source spark keyword into the process-wide 5-slot ring."""
    kw, src = _clean_spark(keyword), str(from_source or "").strip()
    state = _slot(create=True) if (kw and src) else None
    if state is None:
        return False
    ts = _now(now)
    sparks = _prune_sparks(state, ts)
    kw_key = kw.casefold()
    for idx, item in enumerate(sparks):
        if _clean_spark(str(item.get("keyword") or "")).casefold() == kw_key:
            orig_from = str(item.get("from_source") or src)
            consumed = list(dict.fromkeys(
                c for c in item.get("consumed_by", ()) if isinstance(c, str) and c
            ))
            if src != orig_from and src not in consumed:
                consumed.append(src)
            sparks.pop(idx)
            sparks.append({"keyword": item["keyword"], "from_source": orig_from, "ts": ts, "consumed_by": consumed})
            state["sparks"] = sparks[-_SPARK_CAP:]
            return True
    sparks.append({"keyword": kw, "from_source": src, "ts": ts, "consumed_by": []})
    state["sparks"] = sparks[-_SPARK_CAP:]
    return True


def take_spark(
    consumer: str,
    *,
    prob: float = 0.5,
    now: float | None = None,
    rng: Any = None,
    accept: Any = None,
) -> str:
    """Probabilistically claim a fresh spark emitted by a different source (prevents same-source echo)."""
    src = str(consumer or "").strip()
    state = _slot(create=False) if src else None
    if state is None:
        return ""
    sparks = _prune_sparks(state, _now(now))
    candidate = None
    clean_kw = ""
    for item in reversed(sparks):
        if item.get("from_source") == src or src in item.get("consumed_by", ()):
            continue
        kw = _clean_spark(str(item.get("keyword") or ""))
        if not kw:
            continue
        if callable(accept):
            try:
                if not accept(kw):
                    continue
            except Exception as exc:
                if _logger is not None:
                    _logger.warning("FocusLease take_spark accept callback failed (%s)", type(exc).__name__)
                continue
        candidate, clean_kw = item, kw
        break
    if candidate is None:
        return ""
    p = max(0.0, min(1.0, float(prob)))
    if p <= 0.0 or (p < 1.0 and (rng if rng is not None else random).random() >= p):
        return ""
    candidate.setdefault("consumed_by", []).append(src)
    return clean_kw


def peek_sparks(*, now: float | None = None) -> list[dict[str, Any]]:
    state = _slot(create=False)
    if state is None:
        return []
    return [{**item, "consumed_by": list(item.get("consumed_by", ()))} for item in _prune_sparks(state, _now(now))]


async def try_acquire(
    owner: str, label: str, ttl: float = 300.0, *,
    bypass_rest: bool = False, prefer_switch_grace: float = 420.0, now: float | None = None,
    day: str | None = None,
) -> str | None:
    state = _slot(create=True)
    if state is None:
        return None
    async with state["lock"]:
        ts, active = _now(now), state["active"]
        if active is not None and ts >= float(active["expires_at"]):
            state["active"] = active = None
        if active is not None:
            return None
        if not bypass_rest:
            if ts < float(state["rest_until"]):
                return None
            recent = _recent_owners(state)
            grace = max(0.0, float(prefer_switch_grace))
            if owner and owner == daily_interest(day=day):
                grace *= 0.5
            grace_base = max(float(state["rest_until"]), float(state["last_ended_at"]))
            if owner and owner in recent and (ts - grace_base) < grace:
                return None
        token = uuid.uuid4().hex
        state["active"] = {
            "owner": str(owner), "label": str(label), "token": token,
            "started_at": ts, "expires_at": ts + max(1.0, float(ttl)),
        }
        return token


async def renew(token: str, ttl: float = 300.0, *, now: float | None = None) -> bool:
    state = _slot(create=False) if token else None
    if state is None:
        return False
    async with state["lock"]:
        ts, active = _now(now), state["active"]
        if not active or active.get("token") != token:
            return False
        if ts >= float(active["expires_at"]):
            state["active"] = None
            return False
        active["expires_at"] = ts + max(1.0, float(ttl))
        return True


async def release(
    token: str, *, rest_range: tuple[float, float] = (180.0, 480.0),
    skip_rest: bool = False, now: float | None = None,
) -> bool:
    state = _slot(create=False) if token else None
    if state is None:
        return False
    async with state["lock"]:
        ts, active = _now(now), state["active"]
        if not active or active.get("token") != token:
            return False
        if ts >= float(active["expires_at"]):
            state["active"] = None
            return False
        owner = str(active.get("owner") or "")
        state["active"] = None
        if not skip_rest:
            lo, hi = sorted((max(0.0, float(rest_range[0])), max(0.0, float(rest_range[1]))))
            state["last_owner"], state["last_ended_at"] = owner, ts
            state["rest_until"] = ts + random.uniform(lo, hi)
            if owner:
                recent = [o for o in _recent_owners(state) if o != owner]
                recent.append(owner)
                state["recent_owners"] = recent[-2:]
        return True


def peek(*, now: float | None = None, day: str | None = None) -> dict[str, Any]:
    state = _slot(create=False)
    preferred = daily_interest(day=day)
    if state is None:
        return {**_IDLE, "daily_interest": preferred}
    ts, active = _now(now), state.get("active")
    live = active is not None and ts < float(active.get("expires_at", 0.0))
    return {
        "busy": live, "owner": str(active.get("owner") or "") if live else "",
        "label": str(active.get("label") or "") if live else "",
        "remaining_sec": round(max(0.0, float(active["expires_at"]) - ts), 1) if live else 0.0,
        "last_owner": str(state.get("last_owner") or ""),
        "recent_owners": _recent_owners(state),
        "rest_remaining_sec": round(max(0.0, float(state.get("rest_until", 0.0)) - ts), 1),
        "daily_interest": preferred,
    }
