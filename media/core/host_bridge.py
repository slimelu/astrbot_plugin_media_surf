"""Optional private-companion, memory and host messaging integrations."""

import asyncio
import importlib
import json
from astrbot.api import logger
import re
import sqlite3
import sys
from datetime import datetime, timedelta, timezone
from inspect import isawaitable
from pathlib import Path
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo

from .owner import private_target
from .sqlite import readonly

SOURCE_PLUGIN = "astrbot_plugin_media_surf"


async def resolve(value):
    return await value if isawaitable(value) else value


async def find_star(context, name):
    getter = getattr(context, "get_all_stars", None)
    stars = await resolve(getter()) if callable(getter) else ()
    return next((getattr(star, "star_cls", None) for star in stars or ()
                 if getattr(star, "name", "") == name and getattr(star, "activated", True)), None)


async def private_api(context):
    plugin = await find_star(context, "astrbot_plugin_private_companion")
    api = getattr(plugin, "extension_api", None)
    return api if getattr(api, "api_version", None) == "companion.product.v1" else None


async def mobile_target_context(context, umo):
    """Resolve exactly one configured account. A UMO alone cannot disambiguate two bots."""
    if not (route := private_target(umo)):
        return None
    api = await private_api(context)
    controller = getattr(api, "controller", None)
    settings = getattr(controller, "settings", None)
    lookup = getattr(getattr(api, "_mobile_together", None), "_target_context", None)
    if not getattr(controller, "_multi_host", False) or not settings or not callable(lookup):
        return None
    platform, user = route
    matches = [account for account in settings.accounts if account.platform_id == platform
               and settings.private_target(platform, account.self_id, user) is not None]
    if len(matches) != 1:
        return None
    account = matches[0]
    resolved = await resolve(lookup(user, platform_id=platform, account_id=account.self_id))
    if resolved:
        ctx = resolved[2]
        scope = ctx.scope
        if (scope.kind.value == "private" and scope.bot_id == account.bot_id
                and (scope.platform, scope.account_id, scope.native_scope_id) == (platform, account.self_id, user)
                and ctx.actor.principal.native_account_id == user):
            return resolved
    return None


async def companion_persona(context, umo):
    from astrbot.core.session_overrides import get_overrides

    overrides = await get_overrides(umo)
    if overrides.get("agent.config.persona.persona_id") or overrides.get("agent.config.persona_id"):
        return None
    resolved = await mobile_target_context(context, umo)
    if not resolved:
        return None
    session, _, ctx = resolved
    guard = session.runtime.controller.native_extensions.persona_guard
    persona = await resolve(guard(ctx.scope, ctx.role_binding))
    if (isinstance(persona, dict) and persona.get("resolved") is True
            and persona.get("persona_id") == ctx.role_binding.role.subject_id
            and persona.get("bot_id") == ctx.scope.bot_id and persona.get("account_id") == ctx.scope.account_id):
        return {"prompt": persona.get("prompt")}
    return None


def quiet_arc(start, end, kind, label):
    return {"start": start, "end": end, "kind": kind, "label": label}


def wake_after_windows(timestamp, arcs):
    """Advance across overlapping clock windows, including windows crossing midnight."""
    current = datetime.fromtimestamp(timestamp).astimezone()
    for _ in range(len(arcs) + 1):
        clock = current.strftime("%H:%M")
        ends = []
        for arc in arcs:
            start, end = arc["start"], arc["end"]
            active = start <= clock < end if start < end else start > end and (clock >= start or clock < end)
            if active:
                wake = current.replace(hour=int(end[:2]), minute=int(end[3:]), second=0, microsecond=0)
                ends.append(wake if wake > current else wake + timedelta(days=1))
        if not ends:
            return current.timestamp()
        current = max(ends)
    return None


def _calendar_busy_arcs(items, now, settings):
    from companion_v2.conversation.busy_gate import AgendaError, Schedule, _busy_interval

    local = now.astimezone()
    start = local.replace(hour=0, minute=0, second=0, microsecond=0)
    end = start + timedelta(days=1)
    windows = set()
    for item in items:
        if not isinstance(item, dict) or item.get("kind") != "role_plan" or item.get("state") != "accepted":
            continue
        try:
            schedule = Schedule.restore(item.get("schedule"))
            duration = timedelta(minutes=int(item.get("duration_minutes")))
            if schedule is None or duration <= timedelta():
                continue
            exceptions = item.get("exceptions") or {}
            sequence = schedule.first_at_or_after(start - duration)
            candidates = []
            while sequence is not None:
                original = schedule.at(sequence)
                if original is None or original >= end:
                    break
                if str(sequence) not in exceptions:
                    candidates.append(original)
                sequence += 1
            candidates.extend(datetime.fromisoformat(moved) for moved in exceptions.values() if moved)
            for occurrence in candidates:
                if occurrence.tzinfo is None or not start - duration < occurrence < end:
                    continue
                found = _busy_interval(item, occurrence, settings)
                if found:
                    windows.add((occurrence, found[0]))
        except (AgendaError, TypeError, AttributeError, ValueError, OverflowError):
            continue
    return [quiet_arc(left.astimezone().strftime("%H:%M"), right.astimezone().strftime("%H:%M"),
                      "busy", "陪伴日程忙碌") for left, right in sorted(windows)]


def _companion_quiet_arcs(runtime, ctx, prefs, now, sleep_until):
    from companion_v2.proactive.configuration import pause_time
    from companion_v2.role_work.life import rest_gate

    settings = rest_gate.read_settings(runtime, ctx)
    local = rest_gate._local_datetime(now, settings.sleep_timezone)
    midnight = local.replace(hour=0, minute=0, second=0, microsecond=0)
    arcs, contact_wakes, contact_silent = [], [], False
    grace_until = 0
    if settings.enable_rest_reply_simulation:
        for start, end in settings.windows():
            left, right = midnight + timedelta(minutes=start), midnight + timedelta(minutes=end)
            nap = 10 * 60 <= start <= 16 * 60 and end - start <= 4 * 60
            arcs.append(quiet_arc(left.astimezone().strftime("%H:%M"), right.astimezone().strftime("%H:%M"),
                                  "nap" if nap else "sleep", "陪伴午休静默" if nap else "夜间睡眠静默"))
    elif settings.sleep_enabled:
        hour, minute = map(int, settings.sleep_time.split(":"))
        left = midnight.replace(hour=hour, minute=minute)
        right = left + timedelta(minutes=settings.sleep_minutes)
        arcs.append(quiet_arc(left.astimezone().strftime("%H:%M"), right.astimezone().strftime("%H:%M"),
                              "sleep", "夜间睡眠静默"))
    if sleep_until and not any(arc["kind"] in {"sleep", "nap"} for arc in arcs):
        receipts = rest_gate.sleep_receipts(runtime, ctx)
        activity = receipts[-1] if receipts else None
        started = getattr(activity, "created_at", None) or now
        arcs.append(quiet_arc(started.astimezone().strftime("%H:%M"), sleep_until.astimezone().strftime("%H:%M"),
                              "sleep", "陪伴睡眠静默"))
    for values in (getattr(prefs, "values", None), getattr(prefs, "local_values", None)):
        if not values:
            continue
        for key in ("pause_until", "chat.pause_until"):
            until = pause_time(values[key])
            if until and until > now:
                contact_wakes.append(until)
                contact_silent = True
        if not values["quiet_enabled"]:
            continue
        local_now = now.astimezone(ZoneInfo(values["quiet_timezone"]))
        h1, m1 = map(int, values["quiet_start"].split(":"))
        h2, m2 = map(int, values["quiet_end"].split(":"))
        left = local_now.replace(hour=h1, minute=m1, second=0, microsecond=0)
        right = local_now.replace(hour=h2, minute=m2, second=0, microsecond=0)
        if left == right:
            contact_silent = True
            contact_wakes.append(None)
            continue
        arc = quiet_arc(left.astimezone().strftime("%H:%M"), right.astimezone().strftime("%H:%M"),
                        "busy", "陪伴免打扰")
        if arc not in arcs:
            arcs.append(arc)
        ready = wake_after_windows(now.timestamp(), [arc])
        if ready and ready > now.timestamp():
            contact_silent = True
            contact_wakes.append(datetime.fromtimestamp(ready).astimezone())
    if not sleep_until:
        grace = rest_gate.awake_grace(rest_gate.document(runtime, ctx), now=now)
        if grace["active"]:
            sleep = (rest_gate.sleep_context(runtime, ctx, now=now, settings=settings)
                     if settings.enable_rest_reply_simulation else
                     rest_gate.active_sleep_execution(runtime, ctx, now=now))
            if sleep.get("resting") and grace["sleep"] == rest_gate.sleep_grace_key(sleep):
                grace_until = grace["until"].timestamp()
    arcs = list({(arc["start"], arc["end"]): arc for arc in reversed(arcs)}.values())[::-1]
    return arcs, contact_silent, contact_wakes, grace_until


async def companion_state(context, umo):
    state = {"available": False, "silent": False, "busy": False, "idle_ready": False,
             "wake_at": 0, "idle_ready_at": 0, "quiet_arcs": None}
    try:
        if not (resolved := await mobile_target_context(context, umo)):
            state["installed"] = await find_star(context, "astrbot_plugin_private_companion") is not None
            return state
        session, app, ctx = resolved
        from companion_v2.conversation.busy_gate import SettingsReader, busy_items, readable_items
        from companion_v2.conversation.native_turns import foreground_busy, latest_turn_activity

        now, runtime, sched = app.now(), session.runtime, app.contact_schedule
        result = sched.contacts.preferences.read(ctx, observed_at=now)
        prefs = result.unwrap() if getattr(result, "is_success", False) else None
        if prefs is None:
            state.update(available=False, installed=True, silent=True, busy=False, idle_ready=False, wake_at=None)
            logger.debug("Companion preferences unavailable; holding conservatively")
            return state
        sleep_until = sched._sleep_hold(ctx, {}, now)
        busy_until = sched._busy_hold(ctx, {}, now)
        silent = bool(sleep_until is not None or (
            prefs.reason("chat", ignore_master_switch=True)
            in {"proactive_quiet_hours", "proactive_paused"}
        ))
        busy = bool(foreground_busy(runtime, ctx))
        items = readable_items(runtime, ctx)
        busy_settings = SettingsReader(runtime).read(ctx)
        matches = busy_items(items, now=now, settings=busy_settings)
        if matches:
            busy_until = max(filter(None, (busy_until, *(match[0] for match in matches))))
        state.update(available=True, silent=silent, busy=bool(busy or busy_until),
                     idle_ready_at=None,
                     wake_at=max((bound.timestamp() for bound in (sleep_until, busy_until) if bound), default=0))
        try:
            arcs, contact_silent, wakes, grace_until = _companion_quiet_arcs(runtime, ctx, prefs, now, sleep_until)
            state["quiet_arcs"] = arcs + _calendar_busy_arcs(items, now, busy_settings)
            state["awake_until"] = grace_until
            if contact_silent and silent:
                state["wake_at"] = None if None in wakes else max(
                    [state["wake_at"], *(bound.timestamp() for bound in wakes)]
                )
        except Exception as error:
            logger.debug("Companion windows unavailable (%s)", type(error).__name__)
        if silent and not state["wake_at"]:
            state["wake_at"] = None
        observation = latest_turn_activity(runtime, ctx.key)
        turn = dict(observation) if observation is not None else {}
        activity = [datetime.fromisoformat(turn[key]) for key in ("observed_at", "phase_at", "last_sent_at")
                    if turn and turn.get(key)]
        idle_seconds = max(300, sched._post_reply_idle_seconds(prefs))
        ready_at = (max(activity) + timedelta(seconds=idle_seconds)).timestamp() if activity else 0
        state["idle_ready_at"] = None if busy else ready_at
        state["idle_ready"] = bool(not silent and not state["busy"] and ready_at <= now.timestamp())
    except Exception as error:
        state["installed"] = True  # Never bypass a loaded companion on a transient lookup failure.
        logger.debug("Companion state unavailable (%s)", type(error).__name__)
    return state


_BILI_AGENDA_NEG = r"(?:不要|别再|不再|停止|禁止|避免|切忌|不|别|勿|少|戒|停|禁)\s*(?:去|再|掉|乱|一直|老|总)?\s*"
_BILI_AGENDA_BRAND = re.compile(
    rf"(?P<neg>{_BILI_AGENDA_NEG})?(?:(?:刷|逛|看|打开|点开|玩)\s*(?:一?会儿?|会|个|点)?\s*)?(?:b站|哔哩哔哩|bilibili|小破站)",
    re.I,
)
_BILI_AGENDA_VIDEO = re.compile(
    rf"(?P<neg>{_BILI_AGENDA_NEG})?(?:(?:刷|看)\s*(?:一?会儿?|会|个|点|几个|几条|两眼)?\s*视频|(?:看|追)\s*(?:一?会儿?|会|个|点)?\s*(?:新番|番剧)|追番)",
    re.I,
)
_BILI_AGENDA_EXCLUDE = re.compile(
    r"视频会议|视频通话|视频电话|视频面试|视频剪辑|剪视频|拍视频|录视频|发视频|抖音|小红书|贴吧|微博|微信|快手|看小说|看书|看漫画|看电影|番茄小说",
    re.I,
)


def _empty_bili_agenda():
    return {"available": False, "has_bili_plan": False, "active_bili_slot": None, "next_bili_slot": None, "slots": []}


def _is_bili_agenda_text(text):
    if not isinstance(text, str) or not text.strip():
        return False
    brand_matches = list(_BILI_AGENDA_BRAND.finditer(text))
    if brand_matches:
        return any(match.group("neg") is None for match in brand_matches)
    if _BILI_AGENDA_EXCLUDE.search(text):
        return False
    return any(match.group("neg") is None for match in _BILI_AGENDA_VIDEO.finditer(text))


def _role_plan_occurrences(item, day_start, day_end, duration):
    exceptions = item.get("exceptions") if isinstance(item.get("exceptions"), dict) else {}
    raw_schedule = item.get("schedule")
    candidates = []
    try:
        from companion_v2.agenda.models import AgendaError, Schedule
    except ImportError:
        Schedule = None
        AgendaError = ValueError

    if Schedule is not None:
        try:
            schedule = Schedule.restore(raw_schedule)
            if schedule is None:
                return []
            sequence = schedule.first_at_or_after(day_start - duration)
            while sequence is not None:
                original = schedule.at(sequence)
                if original is None or original >= day_end:
                    break
                if str(sequence) not in exceptions:
                    candidates.append((str(sequence), original))
                sequence += 1
        except (AgendaError, KeyError, TypeError, AttributeError, ValueError, OverflowError):
            return []
    elif isinstance(raw_schedule, dict) and raw_schedule.get("frequency", "once") == "once":
        anchor = raw_schedule.get("anchor")
        if isinstance(anchor, str) and anchor and "0" not in exceptions:
            try:
                candidates.append(("0", datetime.fromisoformat(anchor)))
            except (ValueError, TypeError):
                pass
    for seq, moved in exceptions.items():
        if isinstance(moved, str) and moved:
            try:
                candidates.append((str(seq), datetime.fromisoformat(moved)))
            except (ValueError, TypeError):
                continue
    return candidates


def _read_bili_agenda_from_db(db_path, owner_key, now, *, buffer_minutes=15):
    local = now.astimezone() if now.tzinfo is not None else now.astimezone()
    day_start = local.replace(hour=0, minute=0, second=0, microsecond=0)
    day_end = day_start + timedelta(days=1)
    slots = []
    seen = set()
    with readonly(db_path, timeout=0.25) as db:
        db.execute("PRAGMA query_only=ON")
        rows = db.execute("""
            SELECT record_json FROM calendar_records
            WHERE owner_key = ?
              AND json_valid(record_json)
              AND json_extract(record_json, '$.kind') = 'role_plan'
              AND json_extract(record_json, '$.state') = 'accepted'
        """, (owner_key,)).fetchall()
    for (raw_json,) in rows:
        try:
            item = json.loads(raw_json)
            if not isinstance(item, dict) or item.get("kind") != "role_plan" or item.get("state") != "accepted":
                continue
            minutes = int(item.get("duration_minutes") or 0)
            if minutes <= 0:
                continue
            duration = timedelta(minutes=minutes)
            title = " ".join(str(item.get("title") or "").split())[:120]
            presence = " ".join(str(item.get("presence") or "").split())[:40]
            details = item.get("details") if isinstance(item.get("details"), dict) else {}
            for seq, occurrence in _role_plan_occurrences(item, day_start, day_end, duration):
                if occurrence.tzinfo is None or not (day_start - duration < occurrence < day_end):
                    continue
                detail = " ".join(str(details.get(seq, item.get("detail")) or "").split())[:240]
                if not _is_bili_agenda_text(f"{title} {detail} {presence}"):
                    continue
                start_local = occurrence.astimezone(day_start.tzinfo)
                end_local = start_local + duration
                key = (int(start_local.timestamp()), int(end_local.timestamp()), title)
                if key in seen:
                    continue
                seen.add(key)
                slots.append({
                    "title": title,
                    "start": start_local.strftime("%H:%M"),
                    "end": end_local.strftime("%H:%M"),
                    "start_ts": start_local.timestamp(),
                    "end_ts": end_local.timestamp(),
                })
        except (KeyError, ValueError, TypeError, AttributeError, OverflowError, RecursionError):
            continue
    slots.sort(key=lambda row: (row["start_ts"], row["end_ts"]))
    now_ts = local.timestamp()
    buf = max(0, int(buffer_minutes)) * 60
    active = next((s for s in slots if s["start_ts"] <= now_ts <= s["end_ts"]), None)
    if active is None:
        active = next((s for s in slots if s["start_ts"] - buf <= now_ts <= s["end_ts"] + buf), None)
    upcoming = next((s for s in slots if s["start_ts"] - buf > now_ts), None)
    return {
        "available": True,
        "has_bili_plan": bool(slots),
        "active_bili_slot": active,
        "next_bili_slot": upcoming,
        "slots": slots,
    }


def _calendar_owner_key(ctx):
    if explicit := getattr(ctx, "calendar_owner_key", None):
        return str(explicit)
    from companion_v2.agenda.records import calendar_role_owner
    from companion_v2.execution.models import digest

    return digest(["calendar-role.v1", calendar_role_owner(ctx)])


async def companion_bili_agenda(context, umo, *, now=None, buffer_minutes=15):
    """Read today's accepted role_plan Bilibili/video slots for this exact private owner."""
    try:
        async with asyncio.timeout(2):
            resolved = await mobile_target_context(context, umo)
        if not resolved:
            return _empty_bili_agenda()
        session, app, ctx = resolved
        db_path = Path(session.runtime.database_path)
        owner_key = _calendar_owner_key(ctx)
        current = now if now is not None else (
            app.now() if callable(getattr(app, "now", None)) else datetime.now().astimezone()
        )
        async with asyncio.timeout(2):
            return await asyncio.to_thread(
                _read_bili_agenda_from_db, db_path, owner_key, current, buffer_minutes=buffer_minutes,
            )
    except (OSError, sqlite3.Error, TimeoutError, ValueError, TypeError, AttributeError, ImportError) as error:
        logger.debug("Companion Bili agenda unavailable (%s)", type(error).__name__)
        return _empty_bili_agenda()
    except Exception as error:
        logger.debug("Companion Bili agenda unavailable (%s)", type(error).__name__)
        return _empty_bili_agenda()


async def send_to_owner(context, umo, text, operation_key, *, still_owner=None):
    if not (target := private_target(umo)):
        return False
    try:
        api = await private_api(context)
        if callable(send := getattr(api, "send_reality_touch_chat", None)):
            if still_owner is not None and not still_owner():
                return False
            try:
                return await resolve(send(umo, text, user_id=target[1], operation_key=operation_key))
            except Exception as error:
                if getattr(error, "code", None) != "reality_delivery_inactive":
                    raise
        from astrbot.api.event import MessageChain
        if still_owner is not None and not still_owner():
            return False
        return await context.send_message(umo, MessageChain().message(text))
    except Exception as error:
        logger.warning("Owner delivery failed (%s)", type(error).__name__)
        return False


_SHARE_LINK = re.compile(r"\[[^\]\r\n]+\]\(https?://[^)\s]+\)|<?https?://[^\s<>）)\]，。！？；、]+>?", re.I)


async def _share_conversation_id(context, umo):
    try:
        async with asyncio.timeout(2):
            return await context.conversation_manager.get_curr_conversation_id(umo)
    except Exception as error:
        logger.debug("Share conversation lookup unavailable (%s)", type(error).__name__)
        return None


async def _archive_share(context, umo, cid, text):
    """Only the direct host fallback needs an assistant history entry."""
    try:
        from astrbot.core.utils.session_lock import session_lock_manager

        async with asyncio.timeout(3), session_lock_manager.acquire_lock(umo):
            manager = context.conversation_manager
            conversation = await manager.get_conversation(umo, cid)
            if conversation is None:
                return
            history = conversation.history
            if isinstance(history, str):
                history = json.loads(history or "[]")
            if isinstance(history, list):
                await manager.update_conversation(umo, cid, history=[
                    *history, {"role": "assistant", "content": text},
                ])
    except Exception as error:
        logger.debug("Direct share history unavailable (%s)", type(error).__name__)


async def _reality_receipt_scope(context, umo):
    try:
        async with asyncio.timeout(2):
            resolved = await mobile_target_context(context, umo)
        if resolved:
            session, _, origin = resolved
            return Path(session.runtime.database_path), origin.key
    except Exception as error:
        logger.debug("Share receipt scope unavailable (%s)", type(error).__name__)
    return None


def _reality_confirmed(scope, operation_key):
    """Read the original dispatch receipt even if the active persona switched."""
    if not scope:
        return False
    try:
        from companion_v2.execution.models import digest

        path, context_key = scope
        operation = "reality-chat-" + digest([context_key, operation_key])
        with readonly(path) as db:
            receipt = db.execute(
                "SELECT state FROM operations WHERE operation_id = ? AND owner = 'reality.chat'", (operation,)
            ).fetchone()
        return receipt == ("completed",)
    except Exception as error:
        logger.debug("Share receipt unavailable (%s)", type(error).__name__)
    return False


def _card_text(value, limit):
    return " ".join(_SHARE_LINK.sub("", str(value or "")).split())[:limit].strip()


async def _qq_card(context, target, url, card, summary, still_owner):
    """False allows URL fallback. None stops retries without confirming delivery."""
    platform, peer = target
    if platform.lower() == "wechat" or not re.fullmatch(r"[1-9][0-9]*", peer):
        return False
    try:
        adapter = context.get_platform_inst(platform)
        meta = adapter.meta()
        if meta.id != platform or meta.name != "aiocqhttp":
            return False
        bot = adapter.get_client()
        (account,) = bot._wsr_api_clients
        if not re.fullmatch(r"[1-9][0-9]*", str(account)):
            return False
        kind, title, author, pic = card
        pic = str(pic or "").strip()
        if pic.startswith("//"):
            pic = "https:" + pic
        parts = urlsplit(pic)
        if (parts.scheme not in {"http", "https"} or not parts.hostname or parts.username is not None
                or any(c.isspace() for c in pic)):
            return False
        label = "哔哩哔哩" if kind == "bili" else "抖音"
        title = _card_text(title, 80) or _card_text(summary, 80) or label
        desc = " · ".join(filter(None, (_card_text(author, 36), _card_text(summary, 80)))) or label
    except Exception as error:
        logger.warning("QQ card unavailable (%s)", type(error).__name__)
        return False

    try:
        from aiocqhttp.exceptions import ActionFailed, ApiNotAvailable
    except ImportError:
        return False

    async def action(name, **kwargs):
        async with asyncio.timeout(4):
            result = await bot.call_action(name, self_id=account, **kwargs)
        if result is False or isinstance(result, dict) and (
                result.get("status") == "failed" or result.get("retcode", 0) not in (0, "0")):
            raise ActionFailed(result if isinstance(result, dict) else {"status": "failed"})
        return result

    def _qq_card_rejected(error):
        if isinstance(error, ApiNotAvailable):
            return True
        if not isinstance(error, ActionFailed) or not isinstance(error.result, dict):
            return False
        result = error.result
        if result.get("status") != "failed" or result.get("data") not in (None, {}):
            return False
        if re.search(
            r"超时|网络|未知|断开|断连|time[ _-]?out|timed out|unknown|no delivery result|"
            r"disconnect|connection|no response|failed to decode|econnreset|etimedout|network|socket|reset|eof",
            str(result), re.I,
        ):
            return False
        if result.get("retcode") in (1400, 1404, "1400", "1404"):
            return True
        allowed = {
            "invalid parameter", "missing parameter", "not configured", "参数错误", "缺少参数", "未配置",
            "unsupported", "unsupported action", "api not found", "action not found", "not supported",
            "不支持", "接口不存在", "参数无效", "格式错误", "invalid json", "invalid ark", "ark rejected",
            "json message not supported", "unsupported segment", "unsupported message type",
        }
        reasons = [result.get(k) for k in ("message", "wording", "reason", "error") if result.get(k)]
        return bool(reasons) and all(isinstance(v, str) and v.strip().lower() in allowed for v in reasons)

    async def deliver(name, **kwargs):
        if still_owner is not None and not still_owner():
            return None
        try:
            # aiocqhttp unwraps successful responses, including null data.
            await action(name, user_id=int(peer), **kwargs)
            return True
        except Exception as error:
            rejected = _qq_card_rejected(error)
            logger.warning("QQ %s %s (%s)", name, "rejected; fallback allowed" if rejected else "unknown; no retry",
                           type(error).__name__)
            return False if rejected else None

    if kind == "bili":
        if still_owner is not None and not still_owner():
            return None
        try:
            signed = await action("get_mini_app_ark", type="bili", title=title, desc=desc,
                                  picUrl=pic, jumpUrl=url)
            ark = signed.get("data", signed)
            if isinstance(ark, str):
                ark = json.loads(ark)
            if not ark.get("app") or not ark.get("meta"):
                raise ValueError("empty Ark")
            payload = json.dumps(ark, ensure_ascii=False)
        except Exception as error:
            logger.warning("QQ mini signing failed (%s)", type(error).__name__)
        else:
            result = await deliver("send_private_msg", message=[{"type": "json", "data": {"data": payload}}])
            if result is not False:
                return result
    return await deliver("send_tuwen_ark", title=title, desc=desc, preview_url=pic, jump_url=url)


class ShareRejected(Exception):
    """OneBot explicitly rejected the first bubble."""


def _rejected(error):
    try:
        from aiocqhttp.exceptions import ActionFailed
    except ImportError:
        return False

    if not isinstance(error, ActionFailed) or not isinstance(error.result, dict):
        return False
    result = error.result
    if result.get("status") != "failed" or result.get("data") not in (None, {}):
        return False
    if re.search(r"超时|网络|未知|断开|断连|time[ _-]?out|timed out|unknown|no delivery result|"
                 r"disconnect|connection|no response|failed to decode|econnreset|etimedout|network|socket|reset|eof",
                 str(result), re.I):
        return False
    allowed = {
        "invalid parameter", "missing parameter", "not configured", "参数错误", "缺少参数", "未配置",
        "wechat desktop deferred: fullscreen_wait_expired", "wechat desktop deferred: input_busy",
        "wechat desktop deferred: window_missing", "wechat desktop deferred: screen_locked",
        "wechat desktop deferred: manual_pause", "wechat desktop deferred: foreground_check_error",
    }
    reasons = [result.get(k) for k in ("message", "wording", "reason", "error") if result.get(k)]
    return bool(reasons) and all(isinstance(v, str) and v.strip().lower() in allowed for v in reasons)


def share_target(qq, wechat, mode, *, recent_activity=None, context=None):
    qq_ok = qq if is_qq_private_umo(qq, context=context) else ""
    wechat_ok = wechat if private_target(wechat) else ""
    if mode == "wechat_only":
        return wechat_ok
    if mode == "active_recent":
        candidates = [umo for umo in (qq_ok, wechat_ok) if umo]
        if not candidates:
            return ""
        if isinstance(recent_activity, dict) and recent_activity:
            best = ""
            best_ts = 0.0
            for umo in candidates:
                raw = recent_activity.get(umo)
                try:
                    ts = float(raw) if raw is not None and not isinstance(raw, bool) else 0.0
                except (TypeError, ValueError):
                    ts = 0.0
                if ts > best_ts:
                    best_ts = ts
                    best = umo
            if best:
                return best
        return qq_ok or wechat_ok
    return qq_ok


SHARE_SEND_TIMEOUT = 45.0


async def send_share_two_part(context, umo, text, url, base_key, on_text_sent, *, still_owner=None, card=None, summary="",
                              receipt=None):
    """Send at most two bubbles; a confirmed first bubble counts as one share."""
    if receipt is not None:
        receipt.update(text="", url_sent=False)
    text = _SHARE_LINK.sub("", text).strip().strip(" \t\r\n:：").strip()
    if not (target := private_target(umo)) or not text or text.upper() == "SKIP":
        return False
    if target[0].lower() == "wechat" and len(text) > 220:
        head = text[:220]
        end = max(head.rfind(ch) for ch in "。！？；，…\n")
        text = head[:end + 1].rstrip() if end >= 0 else head.rstrip()
    url = url.strip()
    try:
        parts = urlsplit(url)
        if (parts.scheme not in {"http", "https"} or not parts.hostname or parts.username is not None
                or any(char.isspace() for char in url)):
            url = ""
    except ValueError:
        url = ""

    history = []
    cid = None
    try:
        async with asyncio.timeout(2):
            api = await private_api(context)
        native_send = getattr(api, "send_reality_touch_chat", None)
        native = callable(native_send)
        receipt_scope = await _reality_receipt_scope(context, umo) if native else None
        for suffix, body in (("text", text), ("url", url)):
            if not body:
                break
            if suffix == "url" and card:
                result = await _qq_card(context, target, url, card, summary, still_owner)
                if result is not False:
                    if receipt is not None:
                        receipt["url_sent"] = result is True
                    return True
            key = f"{base_key}:{suffix}"
            sent = False
            if native:
                if still_owner is not None and not still_owner():
                    return suffix == "url"
                try:
                    async with asyncio.timeout(SHARE_SEND_TIMEOUT):
                        sent = await resolve(native_send(umo, body, user_id=target[1], operation_key=key))
                except asyncio.CancelledError:
                    if suffix == "text" and _reality_confirmed(receipt_scope, key):
                        on_text_sent()
                    raise
                except Exception as error:
                    if suffix == "text" and getattr(error, "code", None) == "reality_delivery_inactive":
                        native = False
                    else:
                        if suffix == "text" and _rejected(error) and not _reality_confirmed(receipt_scope, key):
                            raise ShareRejected from error
                        logger.warning("Share %s receipt returned with %s", suffix, type(error).__name__)
                if native and sent is not True:
                    sent = _reality_confirmed(receipt_scope, key)
            if not native:
                from astrbot.api.event import MessageChain

                if suffix == "text":
                    cid = await _share_conversation_id(context, umo)
                if still_owner is not None and not still_owner():
                    return suffix == "url"
                try:
                    async with asyncio.timeout(SHARE_SEND_TIMEOUT):
                        sent = await context.send_message(umo, MessageChain().message(body))
                except Exception as error:
                    if suffix == "text" and _rejected(error):
                        raise ShareRejected from error
                    logger.warning("Direct share %s failed (%s)", suffix, type(error).__name__)
                if sent is True:
                    history.append(body)
            if sent is not True:
                return suffix == "url"
            if receipt is not None:
                if suffix == "text":
                    receipt["text"] = body
                else:
                    receipt["url_sent"] = True
            if suffix == "text":
                on_text_sent()
                if url:
                    await asyncio.sleep(1.2)
        return True
    finally:
        if history and cid:
            await _archive_share(context, umo, cid, "\n".join(history))


async def _memory_companion(context):
    plugin = await find_star(context, "astrbot_plugin_memory_companion")
    bridge = getattr(plugin, "memory_companion", None) or getattr(plugin, "bridge", None)
    lifecycle = getattr(bridge, "bridge_lifecycle_status", None)
    if callable(lifecycle) and not (await resolve(lifecycle())).get("active"):
        return None
    return bridge


async def archive_highlights(context, *legacy_sources):
    try:
        bridge = await _memory_companion(context)
        if callable(archive := getattr(bridge, "archive_expired_surfing_highlights", None)):
            # Historical cards keep the source persisted before the local rename.
            for source in (SOURCE_PLUGIN, "astrbot_plugin_dsh_media", *legacy_sources):
                await resolve(archive(source))
            return True
    except Exception as error:
        logger.warning("Surfing highlight expiry failed (%s)", type(error).__name__)
    return False


async def record_highlight(context, *, source=None, session_id=None, **record):
    try:
        bridge = await _memory_companion(context)
        if callable(write := getattr(bridge, "record_surfing_highlight", None)):
            resolved_session = session_id or source or ""
            return bool(await resolve(write(
                source_plugin="astrbot_plugin_dsh_media",
                session_id=resolved_session,
                **record,
            )))
    except Exception as error:
        logger.warning("Surfing highlight write failed (%s)", type(error).__name__)
    return False


async def archive_novel_highlights_ahead(context, *, book_title, max_chapter_idx, book_id=""):
    try:
        bridge = await _memory_companion(context)
        if callable(archive := getattr(bridge, "archive_novel_highlights_ahead", None)):
            return int(await resolve(archive(
                book_title=book_title,
                max_chapter_idx=max_chapter_idx,
                book_id=book_id,
            )) or 0)
    except Exception as error:
        logger.warning("Novel highlight spoiler archive failed (%s)", type(error).__name__)
    return 0


_FOOD_MEAL_SPECS = (
    ("breakfast", "早饭", re.compile(r"早饭|早餐"), 6 * 60, 9 * 60 + 30, re.compile(r"午饭|午餐|晚饭|晚餐")),
    ("lunch", "午饭", re.compile(r"午饭|午餐"), 10 * 60 + 30, 14 * 60, re.compile(r"早饭|早餐|晚饭|晚餐")),
    ("dinner", "晚饭", re.compile(r"晚饭|晚餐"), 16 * 60 + 30, 20 * 60 + 30, re.compile(r"早饭|早餐|午饭|午餐")),
)
_FOOD_EXCLUDE_RE = re.compile(
    r"餐后|饭后|早饭后|早餐后|午饭后|午餐后|晚饭后|晚餐后|吃完.*后|用完餐|散步|烤饼干|剥橘子|点心|零食|瓜子|泡茶|买菜"
)
_FOOD_MEAL_PRESENCE_RE = re.compile(r"早饭|早餐|午饭|午餐|晚饭|晚餐|吃饭|用餐|做饭|干饭|觅食|下厨|外卖|食堂|餐")
_FOOD_LEAD_MINUTES = 40
_FOOD_SNACK_MINUTES = 30
_FOOD_SLEEP_BUFFER_MINUTES = 120


def _strip_surrogates(text):
    return "".join(c for c in text if not 0xD800 <= ord(c) <= 0xDFFF)


_KNOWN_QQ_ADAPTER_IDS = frozenset({"default", "qq", "aiocqhttp"})


def is_qq_private_umo(umo, *, context=None):
    target = private_target(umo)
    if not target or not re.fullmatch(r"[1-9][0-9]*", target[1]):
        return False
    platform = target[0]
    get_inst = getattr(context, "get_platform_inst", None) if context is not None else None
    if callable(get_inst):
        try:
            adapter = get_inst(platform)
            meta = adapter.meta() if adapter is not None and callable(getattr(adapter, "meta", None)) else None
            meta_id = str(getattr(meta, "id", "") or "").strip()
            meta_name = str(getattr(meta, "name", "") or "").strip().lower()
        except Exception:
            return False
        if meta is None or meta_name != "aiocqhttp":
            return False
        return not meta_id or meta_id == platform
    return platform.lower() in _KNOWN_QQ_ADAPTER_IDS


def _ceil_to_5min(dt):
    base = dt.replace(second=0, microsecond=0)
    rem = base.minute % 5
    if rem == 0 and dt.second == 0 and dt.microsecond == 0:
        return base
    return base + timedelta(minutes=(5 - rem) if rem else 5)


def _is_ordinary_single_role_plan(record):
    if not isinstance(record, dict):
        return False
    if record.get("kind") != "role_plan" or record.get("state") != "accepted":
        return False
    if not isinstance(record.get("id"), str) or not record["id"].strip():
        return False
    if type(record.get("revision")) is not int or record["revision"] < 1:
        return False
    if type(record.get("duration_minutes")) is not int or not 1 <= record["duration_minutes"] <= 1440:
        return False
    schedule = record.get("schedule")
    if not isinstance(schedule, dict):
        return False
    if schedule.get("frequency", "once") != "once":
        return False
    if schedule.get("count") not in (None, 1):
        return False
    if not isinstance(schedule.get("anchor"), str) or not schedule["anchor"].strip():
        return False
    if record.get("exceptions") or record.get("reminder_id") or record.get("details"):
        return False
    planning = record.get("planning")
    if isinstance(planning, dict):
        if (planning.get("mode") == "refine" or planning.get("refined")
                or planning.get("fixed") is True or planning.get("source") == "weekly_schedule"
                or planning.get("phone_context") or planning.get("source") == "bili_food_craving"):
            return False
    return True


def _record_activity_kind(record):
    planning = record.get("planning") if isinstance(record, dict) else None
    if not isinstance(planning, dict):
        return ""
    raw = planning.get("activity_kind")
    return raw.strip().lower() if isinstance(raw, str) else ""


def _match_meal_role_plan(record, now_local, zone):
    if not _is_ordinary_single_role_plan(record):
        return None
    activity_kind = _record_activity_kind(record)
    if activity_kind and activity_kind != "meal":
        return None
    try:
        anchor = datetime.fromisoformat(record["schedule"]["anchor"])
    except (ValueError, TypeError):
        return None
    if anchor.tzinfo is None:
        return None
    anchor_local = anchor.astimezone(zone)
    if anchor_local.date() != now_local.date():
        return None
    if anchor_local - now_local < timedelta(minutes=_FOOD_LEAD_MINUTES):
        return None
    title = " ".join(str(record.get("title") or "").split())
    presence = " ".join(str(record.get("presence") or "").split())
    if not title or _FOOD_EXCLUDE_RE.search(title) or (presence and _FOOD_EXCLUDE_RE.search(presence)):
        return None
    start_minutes = anchor_local.hour * 60 + anchor_local.minute
    matched = [spec for spec in _FOOD_MEAL_SPECS if spec[2].search(title)]
    if len(matched) > 1:
        return None
    if len(matched) == 1:
        spec = matched[0]
        if not (spec[3] <= start_minutes <= spec[4]):
            return None
    elif activity_kind == "meal":
        spec = next((item for item in _FOOD_MEAL_SPECS if item[3] <= start_minutes <= item[4]), None)
        if spec is None:
            return None
    else:
        return None
    _, meal_label, _, _, _, other_meals_re = spec
    if presence:
        if not _FOOD_MEAL_PRESENCE_RE.search(presence) or other_meals_re.search(presence):
            return None
    chosen_presence = presence if (presence and len(presence) <= 8) else f"吃{meal_label}"
    return anchor_local, meal_label, chosen_presence[:8]


def _select_food_meal_candidate(records, now_local, zone):
    candidates = []
    for record in records:
        matched = _match_meal_role_plan(record, now_local, zone)
        if matched is not None:
            anchor_local, meal_label, chosen_presence = matched
            explicit_rank = 0 if _record_activity_kind(record) == "meal" else 1
            candidates.append((anchor_local, explicit_rank, record["id"], record, meal_label, chosen_presence))
    if not candidates:
        return None
    candidates.sort(key=lambda item: (item[0], item[1], item[2]))
    anchor_local, _, _, record, meal_label, chosen_presence = candidates[0]
    return record, anchor_local, meal_label, chosen_presence


def _next_bedtime(now_local, sleep_time, sleep_minutes=480):
    raw = str(sleep_time or "").strip()
    match = re.fullmatch(r"(\d{1,2}):(\d{2})", raw)
    if match:
        hour, minute = int(match.group(1)), int(match.group(2))
        if not (0 <= hour <= 23 and 0 <= minute <= 59):
            hour, minute = 23, 30
    else:
        hour, minute = 23, 30
    duration = timedelta(minutes=max(60, sleep_minutes) if type(sleep_minutes) is int else 480)
    base_date = now_local.date()
    tz = now_local.tzinfo
    now_utc = now_local.astimezone(timezone.utc)
    for day_offset in (-1, 0, 1):
        d = base_date + timedelta(days=day_offset)
        bed_start = datetime(d.year, d.month, d.day, hour, minute, tzinfo=tz)
        bed_start_utc = bed_start.astimezone(timezone.utc)
        if bed_start_utc <= now_utc < bed_start_utc + duration:
            return now_local
        if bed_start_utc > now_utc:
            return bed_start
    return now_local


def _scan_free_slot(start_cursor, latest_end, busy_intervals, duration, today_date):
    cursor = start_cursor
    for busy_start, busy_end in busy_intervals:
        if busy_end <= cursor:
            continue
        if busy_start >= cursor + duration:
            break
        cursor = max(cursor, _ceil_to_5min(busy_end))
    if cursor.date() == today_date and cursor + duration <= latest_end:
        return cursor, cursor + duration
    return None


def _find_snack_slot(now_local, busy_intervals, *, sleep_time, sleep_minutes=480,
                     duration_minutes=_FOOD_SNACK_MINUTES):
    bedtime = _next_bedtime(now_local, sleep_time, sleep_minutes)
    buffer_delta = timedelta(minutes=_FOOD_SLEEP_BUFFER_MINUTES)
    if bedtime - now_local < buffer_delta:
        return None, "too_close_to_sleep"
    day_end = now_local.replace(hour=0, minute=0, second=0, microsecond=0) + timedelta(days=1)
    latest_end = min(day_end, bedtime - buffer_delta)
    duration = timedelta(minutes=duration_minutes)
    normalized = sorted(
        (start.astimezone(now_local.tzinfo), end.astimezone(now_local.tzinfo))
        for start, end in busy_intervals
        if isinstance(start, datetime) and isinstance(end, datetime)
        and start.tzinfo is not None and end.tzinfo is not None and end > start
    )
    preferred = _ceil_to_5min(now_local + timedelta(minutes=10))
    slot = _scan_free_slot(preferred, latest_end, normalized, duration, now_local.date())
    if slot is not None:
        return slot, "ok"
    immediate = _ceil_to_5min(now_local)
    if immediate < preferred:
        slot = _scan_free_slot(immediate, latest_end, normalized, duration, now_local.date())
        if slot is not None:
            return slot, "ok"
    return None, "no_slot"


def _snack_period_label(slot_start):
    hour = slot_start.hour
    if hour < 11:
        return "上午加餐"
    if hour < 18:
        return "下午加餐"
    if hour < 21:
        return "晚间加餐"
    return "宵夜加餐"


def _resolve_role_tz_and_sleep(runtime, ctx, fallback_tz):
    sleep_time, sleep_minutes, tz_name = "23:30", 480, ""
    try:
        from companion_v2.role_work.life import rest_gate
        life_settings = rest_gate.read_settings(runtime, ctx)
        if getattr(life_settings, "sleep_time", None):
            sleep_time = str(life_settings.sleep_time)
        if type(getattr(life_settings, "sleep_minutes", None)) is int:
            sleep_minutes = life_settings.sleep_minutes
        if getattr(life_settings, "sleep_timezone", None):
            tz_name = str(life_settings.sleep_timezone)
    except Exception:
        pass
    try:
        from companion_v2.role_work.life.timezone_policy import resolve_role_timezone_policy
        policy = resolve_role_timezone_policy(runtime, ctx, planning_timezone=tz_name or "Asia/Shanghai")
        effective = getattr(policy, "effective_role_timezone", "")
        if isinstance(effective, str) and effective.strip():
            tz_name = effective.strip()
    except Exception:
        pass
    if not tz_name:
        tz_name = str(getattr(fallback_tz, "key", "") or "Asia/Shanghai")
    try:
        zone = ZoneInfo(tz_name)
    except Exception:
        tz_name = "Asia/Shanghai"
        zone = ZoneInfo(tz_name)
    return zone, tz_name, sleep_time, sleep_minutes


def _verify_qq_private_role_context(ctx, umo, controller, *, context=None):
    route = private_target(umo)
    if not route or not is_qq_private_umo(umo, context=context):
        return None, "not_qq_owner"
    platform, user = route
    scope = getattr(ctx, "scope", None)
    if scope is None:
        return None, "missing_scope"
    try:
        from companion_v2.foundation.refs import ScopeKind
        private_kind_value = ScopeKind.PRIVATE.value
    except Exception:
        ScopeKind = None
        private_kind_value = "private"
    scope_kind = getattr(scope, "kind", None)
    kind_val = getattr(scope_kind, "value", scope_kind)
    if (ScopeKind is not None and isinstance(scope_kind, ScopeKind) and scope_kind is not ScopeKind.PRIVATE) or kind_val != private_kind_value:
        return None, "not_private_scope"
    if getattr(scope, "platform", None) is not None and scope.platform != platform:
        return None, "scope_platform_mismatch"
    if getattr(scope, "native_scope_id", None) is not None and scope.native_scope_id != user:
        return None, "scope_user_mismatch"
    principal = getattr(getattr(ctx, "actor", None), "principal", None)
    if getattr(principal, "native_account_id", None) is not None and principal.native_account_id != user:
        return None, "actor_user_mismatch"
    binding = getattr(ctx, "role_binding", None)
    binding_scope = getattr(binding, "scope", None)
    if binding_scope is not None:
        bkind = getattr(binding_scope, "kind", None)
        if getattr(bkind, "value", bkind) != private_kind_value:
            return None, "role_binding_not_private"
        if binding_scope != scope:
            return None, "role_binding_scope_mismatch"
    role = getattr(binding, "role", None)
    role_id = str(getattr(role, "subject_id", "") or "").strip()
    if not role_id:
        return None, "missing_role"
    role_kind = getattr(role, "kind", None)
    if role_kind is not None and getattr(role_kind, "value", role_kind) == "group":
        return None, "group_role_forbidden"

    settings = getattr(controller, "settings", None)
    explicitly_private_role = False
    if settings is not None:
        canonical = getattr(settings, "canonical_role_id", None)
        canon = (lambda rid: canonical(rid) if callable(canonical) and rid else rid)
        canon_role = canon(role_id)
        accounts = getattr(settings, "accounts", None)
        priv_target_fn = getattr(settings, "private_target", None)
        if accounts and callable(priv_target_fn):
            matches = [
                acc for acc in accounts
                if getattr(acc, "platform_id", None) == platform
                and priv_target_fn(platform, getattr(acc, "self_id", None), user) is not None
            ]
            if len(matches) != 1:
                return None, "qq_private_target_ambiguous"
            acc = matches[0]
            if getattr(scope, "account_id", None) is not None and scope.account_id != acc.self_id:
                return None, "scope_account_mismatch"
            if getattr(scope, "bot_id", None) is not None and scope.bot_id != acc.bot_id:
                return None, "scope_bot_mismatch"
        personas = getattr(settings, "personas", None) or ()
        if personas:
            bot_id = getattr(scope, "bot_id", None)
            bot_mappings = [
                p for p in personas
                if bot_id is None or getattr(p, "bot_id", None) == bot_id
            ]
            private_persona = str(getattr(settings, "private_persona", "") or "").strip()
            group_persona = str(getattr(settings, "group_persona", "") or "").strip()
            private_roles = {
                canon(getattr(p, "role_id", ""))
                for p in bot_mappings
                if private_persona and getattr(p, "persona_id", "") == private_persona
            }
            private_roles.discard("")
            if private_persona and private_roles:
                if canon_role not in private_roles:
                    return None, "role_not_private_persona"
                explicitly_private_role = True
            if group_persona and group_persona != private_persona:
                group_roles = {
                    canon(getattr(p, "role_id", ""))
                    for p in bot_mappings
                    if getattr(p, "persona_id", "") == group_persona
                }
                group_roles.discard("")
                if canon_role in (group_roles - private_roles):
                    return None, "group_role_forbidden"
            if bot_mappings:
                all_bot_roles = {canon(getattr(p, "role_id", "")) for p in bot_mappings}
                all_bot_roles.discard("")
                if all_bot_roles and canon_role not in all_bot_roles:
                    return None, "role_not_bound_to_bot"
    if not explicitly_private_role and role_id.startswith("group-"):
        return None, "group_role_forbidden"
    return role_id, "ok"


def _read_calendar_day_state(app, runtime, ctx, now_utc):
    zone, tz_name, sleep_time, sleep_minutes = _resolve_role_tz_and_sleep(runtime, ctx, now_utc.tzinfo)
    now_local = now_utc.astimezone(zone)
    day_start_local = now_local.replace(hour=0, minute=0, second=0, microsecond=0)
    day_end_local = day_start_local + timedelta(days=1)
    day_start_utc = day_start_local.astimezone(timezone.utc)
    day_end_utc = day_end_local.astimezone(timezone.utc)
    records = []
    cursor = ""
    for _ in range(2):
        page = app.calendar.inventory(
            ctx,
            after_id=cursor,
            limit=100,
            kinds=("role_plan",),
            active_since=day_start_utc - timedelta(days=1),
            include_cancelled=False,
            order_by="schedule",
        )
        items = page.get("items") if isinstance(page, dict) else ()
        records.extend(items or ())
        cursor = page.get("next_cursor") if isinstance(page, dict) else None
        if not cursor:
            break
    busy_intervals = []
    occ_partial = False
    occ_fn = getattr(app.calendar, "occurrences", None)
    if callable(occ_fn):
        occ_page = occ_fn(ctx, start=day_start_utc, end=day_end_utc, kinds=("role_plan", "commitment"))
        if not isinstance(occ_page, dict):
            occ_partial = True
        else:
            occ_partial = bool(occ_page.get("partial"))
        for item in (occ_page.get("items") if isinstance(occ_page, dict) else ()) or ():
            if not isinstance(item, dict) or item.get("state") == "cancelled":
                continue
            try:
                start_dt = datetime.fromisoformat(item["start"])
                end_dt = datetime.fromisoformat(item["end"])
                if start_dt.tzinfo is not None and end_dt.tzinfo is not None and end_dt > start_dt:
                    busy_intervals.append((start_dt, end_dt))
            except (KeyError, ValueError, TypeError):
                continue
    else:
        occ_partial = bool(cursor)
        for record in records:
            if not isinstance(record, dict) or record.get("state") == "cancelled":
                continue
            try:
                minutes = int(record.get("duration_minutes") or 0)
                if minutes <= 0:
                    continue
                duration = timedelta(minutes=minutes)
                for _, occ in _role_plan_occurrences(record, day_start_local, day_end_local, duration):
                    if occ.tzinfo is not None:
                        busy_intervals.append((occ, occ + duration))
            except (ValueError, TypeError, AttributeError):
                continue
    return zone, tz_name, now_local, sleep_time, sleep_minutes, records, busy_intervals, occ_partial


def _notify_calendar_changed_sync(controller, app, runtime, ctx, *, action, receipt, observed_at):
    mark_cal = getattr(getattr(app, "state_maintenance", None), "mark_calendar_changed", None)
    if callable(mark_cal):
        try:
            mark_cal(ctx, at=observed_at)
        except Exception as error:
            logger.warning("Companion food craving mark_calendar_changed failed (%s)", type(error).__name__)
    notify = getattr(app, "notify", None)
    if callable(notify):
        try:
            notify()
        except Exception as error:
            logger.warning("Companion food craving app.notify failed (%s)", type(error).__name__)
    if controller is not None:
        try:
            controller_mod = type(controller).__module__
            if "." in controller_mod:
                mod_root = controller_mod.rsplit(".", 1)[0]
                cache_mod_name = f"{mod_root}.perception_summary_cache"
                cache_mod = sys.modules.get(cache_mod_name)
                if cache_mod is None:
                    cache_mod = importlib.import_module(cache_mod_name)
                inv = getattr(cache_mod, "invalidate_perception_cache", None)
                if callable(inv):
                    inv(controller, "native_perception")
        except Exception as error:
            logger.warning("Companion food craving perception cache invalidation failed (%s)", type(error).__name__)
    emitter = getattr(app, "emit_extension_event", None) or getattr(runtime, "emit_extension_event", None)
    has_subs = getattr(app, "has_extension_subscribers", None) or getattr(runtime, "has_extension_subscribers", None)
    if callable(emitter) and (not callable(has_subs) or has_subs("role.state_changed")):
        try:
            from companion_v2.role_work.state.snapshot_projection import build_schedule_changed_payload
            payload = build_schedule_changed_payload(
                app,
                runtime,
                ctx,
                now=observed_at,
                action=f"calendar.{action}",
                source="bili_food_craving",
                extra={"schedule": receipt if isinstance(receipt, dict) else {}},
            )
            emitter("role.state_changed", payload)
        except Exception as error:
            logger.warning("Companion food craving role.state_changed emit failed (%s)", type(error).__name__)


async def companion_apply_food_craving(context, umo, *, craving, title, bvid, now=None, can_commit=None):
    """Apply a Bilibili food craving to today's QQ private companion calendar via CalendarService."""
    if not is_qq_private_umo(umo, context=context):
        return {"status": "skipped", "reason": "not_qq_owner"}
    clean_craving = _strip_surrogates(str(craving or "")).strip()
    if not clean_craving:
        return {"status": "skipped", "reason": "no_craving"}
    clean_title = _strip_surrogates(str(title or ""))
    resolved_day = [""]
    try:
        async with asyncio.timeout(2):
            resolved = await mobile_target_context(context, umo)
            api = await private_api(context)
        if not resolved:
            return {"status": "unavailable", "reason": "companion_unavailable"}
        session, app, ctx = resolved
        calendar = getattr(app, "calendar", None)
        if calendar is None or not callable(getattr(calendar, "command", None)):
            return {"status": "unavailable", "reason": "calendar_unavailable"}
        controller = getattr(api, "controller", None)
        role_id, role_reason = _verify_qq_private_role_context(ctx, umo, controller, context=context)
        if not role_id:
            logger.warning("Companion food craving skipped (%s, bvid=%s)", role_reason, bvid)
            return {"status": "skipped", "reason": role_reason}
        runtime = getattr(session, "runtime", None) or getattr(app, "runtime", None)
        if isinstance(now, datetime):
            observed_at = now if now.tzinfo is not None else now.astimezone()
        elif callable(getattr(app, "now", None)):
            observed_at = app.now()
        else:
            observed_at = datetime.now().astimezone()
        now_utc = observed_at.astimezone(timezone.utc)

        def execute():
            zone, tz_name, now_local, sleep_time, sleep_minutes, records, busy_intervals, occ_partial = (
                _read_calendar_day_state(app, runtime, ctx, now_utc)
            )
            today_str = now_local.date().isoformat()
            resolved_day[0] = today_str
            operation_key = f"bili-food-craving:{role_id}:{today_str}"[:240]
            short_title = " ".join(clean_title.split())[:40].strip() or str(bvid)
            meal = _select_food_meal_candidate(records, now_local, zone)
            if meal is not None:
                record, _, meal_label, chosen_presence = meal
                action = "revise"
                identifier = record["id"]
                expected_revision = record["revision"]
                event_payload = {
                    "kind": "role_plan",
                    "title": f"{meal_label}想吃{clean_craving}",
                    "detail": f"刷B站看到《{short_title}》（{bvid}）馋坏了，{meal_label}改成吃{clean_craving}。",
                    "schedule": record["schedule"],
                    "duration_minutes": record["duration_minutes"],
                    "presence": chosen_presence[:8],
                }
                sources = tuple(record.get("sources") or ())
                if callable(can_commit) and not can_commit():
                    return {"status": "skipped", "reason": "account_changed", "date": today_str}
                receipt = calendar.command(
                    ctx,
                    identifier=identifier,
                    action="revise",
                    expected_revision=expected_revision,
                    operation_key=operation_key,
                    data=event_payload,
                    sources=sources,
                )
            else:
                if occ_partial:
                    logger.warning("Companion food craving skipped create: occurrences partial (%s)", bvid)
                    return {"status": "skipped", "reason": "occurrences_partial", "date": today_str}
                slot, slot_reason = _find_snack_slot(
                    now_local, busy_intervals, sleep_time=sleep_time, sleep_minutes=sleep_minutes,
                )
                if slot is None:
                    return {"status": "skipped", "reason": slot_reason, "date": today_str}
                slot_start, _ = slot
                action = "create"
                period = _snack_period_label(slot_start)
                identifier = f"bili-food-{today_str}"
                event_payload = {
                    "kind": "role_plan",
                    "title": f"{period}：{clean_craving}",
                    "detail": f"刷B站看到《{short_title}》（{bvid}）馋坏了，临时加一顿{clean_craving}。",
                    "schedule": {
                        "anchor": slot_start.astimezone(timezone.utc).isoformat(),
                        "timezone_name": tz_name,
                        "frequency": "once",
                        "interval": 1,
                        "count": None,
                        "fold": 0,
                        "gap_policy": "reject",
                    },
                    "duration_minutes": _FOOD_SNACK_MINUTES,
                    "presence": "吃加餐",
                }
                if callable(can_commit) and not can_commit():
                    return {"status": "skipped", "reason": "account_changed", "date": today_str}
                receipt = calendar.command(
                    ctx,
                    identifier=identifier,
                    action="create",
                    expected_revision=0,
                    operation_key=operation_key,
                    data=event_payload,
                    sources=(),
                    planning={"source": "bili_food_craving", "bvid": str(bvid), "interruptibility": "free"},
                )
            read_fn = getattr(calendar, "read", None)
            if callable(read_fn):
                verified = read_fn(ctx, identifier)
            else:
                verified = calendar.records.get(ctx, identifier)
            if (not isinstance(verified, dict)
                    or verified.get("revision") != receipt.get("revision")
                    or verified.get("title") != event_payload["title"]
                    or len(str(verified.get("presence") or "")) > 8):
                return {"status": "verify_failed", "reason": "readback_mismatch", "date": today_str}
            _notify_calendar_changed_sync(
                controller, app, runtime, ctx, action=action, receipt=receipt, observed_at=now_utc,
            )
            return {
                "status": "revised" if action == "revise" else "created",
                "action": action,
                "event_id": identifier,
                "revision": receipt["revision"],
                "replayed": bool(receipt.get("replayed", False)),
                "title": verified["title"],
                "detail": verified.get("detail", event_payload["detail"]),
                "presence": verified.get("presence", event_payload["presence"]),
                "date": today_str,
            }

        async with asyncio.timeout(5):
            return await asyncio.to_thread(execute)
    except Exception as error:
        code = getattr(error, "code", None) or type(error).__name__
        extra = {"date": resolved_day[0]} if resolved_day[0] else {}
        if code in {"idempotency_key_conflict", "operation_id_conflict", "calendar_exists"}:
            logger.info("Companion food craving already applied today (%s, %s)", code, bvid)
            return {"status": "daily_limit", "reason": str(code), **extra}
        if code == "record_revision_conflict":
            logger.warning("Companion food craving calendar conflict (%s)", bvid)
            return {"status": "conflict", "reason": str(code), **extra}
        if code in {"calendar_disabled", "calendar_unavailable"}:
            logger.debug("Companion food craving skipped (%s)", code)
            return {"status": "unavailable", "reason": str(code), **extra}
        logger.warning("Companion food craving write failed (%s)", code)
        return {"status": "error", "reason": str(code), **extra}
