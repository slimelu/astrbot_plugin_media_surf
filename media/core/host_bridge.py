"""Optional private-companion, memory and host messaging integrations."""

import asyncio
import json
from astrbot.api import logger
import re
from datetime import datetime, timedelta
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
        prefs = result.unwrap() if result.is_success else None
        sleep_until = sched._sleep_hold(ctx, {}, now)
        busy_until = sched._busy_hold(ctx, {}, now)
        silent = sleep_until is not None or (
            prefs is not None and prefs.reason("chat", ignore_master_switch=True)
            in {"proactive_quiet_hours", "proactive_paused"}
        )
        busy = foreground_busy(runtime, ctx)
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
        idle_seconds = max(300, sched._post_reply_idle_seconds(prefs) if prefs is not None else 300)
        ready_at = (max(activity) + timedelta(seconds=idle_seconds)).timestamp() if activity else 0
        state["idle_ready_at"] = None if busy else ready_at
        state["idle_ready"] = (not silent and not state["busy"] and ready_at <= now.timestamp())
    except Exception as error:
        state["installed"] = True  # Never bypass a loaded companion on a transient lookup failure.
        logger.debug("Companion state unavailable (%s)", type(error).__name__)
    return state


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
    """True consumes the URL bubble, including uncertain send outcomes."""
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

    async def deliver(name, **kwargs):
        if still_owner is not None and not still_owner():
            return True
        try:
            # aiocqhttp unwraps successful responses, including null data.
            await action(name, user_id=int(peer), **kwargs)
            return True
        except Exception as error:
            uncertain = not isinstance(error, (ActionFailed, ApiNotAvailable)) or re.search(
                r"timeout|timed out|超时|no delivery result|disconnect|connection closed|connection lost", str(error), re.I)
            logger.warning("QQ %s %s (%s)", name, "unknown; no retry" if uncertain else "failed",
                           type(error).__name__)
            return bool(uncertain)

    if kind == "bili":
        if still_owner is not None and not still_owner():
            return True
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
            if await deliver("send_private_msg", message=[{"type": "json", "data": {"data": payload}}]):
                return True
    return await deliver("send_tuwen_ark", title=title, desc=desc, preview_url=pic, jump_url=url)


async def send_share_two_part(context, umo, text, url, base_key, on_text_sent, *, still_owner=None, card=None, summary=""):
    """Send at most two bubbles; a confirmed first bubble counts as one share."""
    text = _SHARE_LINK.sub("", text).strip().strip(" \t\r\n:：").strip()
    if not (target := private_target(umo)) or not text or text.upper() == "SKIP":
        return False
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
            if suffix == "url" and card and await _qq_card(context, target, url, card, summary, still_owner):
                return True
            key = f"{base_key}:{suffix}"
            sent = False
            if native:
                if still_owner is not None and not still_owner():
                    return suffix == "url"
                try:
                    async with asyncio.timeout(12):
                        sent = await resolve(native_send(umo, body, user_id=target[1], operation_key=key))
                except asyncio.CancelledError:
                    if suffix == "text" and _reality_confirmed(receipt_scope, key):
                        on_text_sent()
                    raise
                except Exception as error:
                    if suffix == "text" and getattr(error, "code", None) == "reality_delivery_inactive":
                        native = False
                    else:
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
                    async with asyncio.timeout(12):
                        sent = await context.send_message(umo, MessageChain().message(body))
                except Exception as error:
                    logger.warning("Direct share %s failed (%s)", suffix, type(error).__name__)
                if sent is True:
                    history.append(body)
            if sent is not True:
                return suffix == "url"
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
            for source in (SOURCE_PLUGIN, *legacy_sources):
                await resolve(archive(source))
            return True
    except Exception as error:
        logger.warning("Surfing highlight expiry failed (%s)", type(error).__name__)
    return False


async def record_highlight(context, **record):
    try:
        bridge = await _memory_companion(context)
        if callable(write := getattr(bridge, "record_surfing_highlight", None)):
            return bool(await resolve(write(source_plugin=SOURCE_PLUGIN, **record)))
    except Exception as error:
        logger.warning("Surfing highlight write failed (%s)", type(error).__name__)
    return False
