"""Build today's clock from persisted activity and scheduler gates."""

import re
from datetime import datetime, timedelta

from .host_bridge import quiet_arc, wake_after_windows
from ..tieba_dive.jobs import awake_minutes, clock_minute


def _node(platform, event, ts, status, title, count=1, detail="", target=""):
    at = datetime.fromtimestamp(ts)
    key = "bvid" if platform == "bili" else "tid"
    pattern = r"BV[A-Za-z0-9]{10}" if key == "bvid" else r"[0-9]{1,24}"
    return {"id": f"{platform}:{event}:{int(ts)}", "minute": at.hour * 60 + at.minute,
            "time": at.strftime("%H:%M"), "status": status, "count": count, "title": title,
            "detail": detail, key: target if re.fullmatch(pattern, str(target or "")) else ""}


def _clusters(rows):
    groups = []
    for row in sorted(rows, key=lambda item: item["ts"]):
        if not groups or row["ts"] - groups[-1][0]["ts"] >= 30 * 60:
            groups.append([])
        groups[-1].append(row)
    return groups


def _arc_fallback(start, end):
    return [quiet_arc(start, end, "sleep", "夜间睡眠静默")] if start != end else []


def _earliest(now, last_round, gap, companion, cooldown, arcs):
    wake, idle = companion.get("wake_at", 0), companion.get("idle_ready_at", 0)
    if wake is None or idle is None:
        return None
    ready = max(now, last_round + gap * 60, wake, idle, cooldown)
    grace_until = companion.get("awake_until", 0)
    if (companion.get("available") and not companion.get("silent") and not companion.get("busy")
            and (not grace_until or ready < grace_until)):
        # A currently inactive arc can be interrupted by awake grace. Future
        # arcs still constrain a window projected into a later rest period.
        moment = datetime.fromtimestamp(now).strftime("%H:%M")
        arcs = [arc for arc in arcs if arc["kind"] not in {"sleep", "nap"} or not (
            arc["start"] <= moment < arc["end"] if arc["start"] <= arc["end"]
            else moment >= arc["start"] or moment < arc["end"])]
    return wake_after_windows(ready, arcs)


def build_clock(surf, surf_cfg, surf_data, dive=None, tieba=None, *, now=None, douyin=None):
    local = (now or datetime.now()).astimezone()
    midnight = local.replace(hour=0, minute=0, second=0, microsecond=0)
    start, end = midnight.timestamp(), (midnight + timedelta(days=1)).timestamp()
    ts = local.timestamp()
    companion = surf_data["companion_state"]
    tb_schedule = (tieba or {}).get("schedule", {})
    tb_companion = tb_schedule.get("companion_state") or {}
    bili_mode = surf_cfg["schedule_mode"]
    tb_mode = tb_schedule.get("schedule_mode")
    companion_mode = bili_mode == "companion" or tb_mode == "companion"
    display_companion = companion if companion.get("available") else tb_companion
    fallback = _arc_fallback(surf_cfg["sleep_start"], surf_cfg["sleep_end"])
    arcs = display_companion.get("quiet_arcs")
    if not companion_mode or not display_companion.get("available") or arcs is None:
        arcs = fallback
    if not companion_mode:
        status, label = "independent", "独立作息"
    elif not display_companion.get("available"):
        status, label = "independent", "独立作息"
    elif display_companion.get("silent"):
        status, label = "silent", "睡眠静默中"
    elif display_companion.get("busy"):
        status, label = "busy", "日程忙碌中"
    elif display_companion.get("idle_ready"):
        status, label = "idle_ready", "清醒空闲"
    else:
        status, label = "cooldown", "互动冷却中"

    watches, actions, jobs = surf.db.clock_activity(start, end)
    bili_nodes = []
    for group in _clusters([*watches, *actions]):
        count = sum("kind" not in row for row in group)
        comment = sum(row.get("kind") in {"comment", "reply"} for row in group)
        share = sum(row.get("kind") == "share" for row in group)
        title = f"刷片 · 看完 {count} 部" if count else f"B 站 · {len(group)} 条互动"
        parts = [f"{comment} 条短评或追评" if comment else "", f"{share} 次推主人" if share else ""]
        bili_nodes.append(_node("bili", "watch", group[0]["ts"], "done", title, count or len(group),
                                " · ".join(filter(None, parts)), group[0]["bvid"]))

    rounds = [job for job in jobs if job["kind"] == "round"]
    cooldown = surf_data["breaker"]["until"]
    if surf_data["running"]:
        running = next((job["due_at"] for job in rounds if job["status"] == "running"), ts)
        running = surf.db.get("last_round_at", running)
        bili_nodes.append(_node("bili", "running", max(start, running), "running", "B 站冲浪进行中"))
    if surf_cfg["enabled"] and surf_data["today_watched"] < surf_cfg["daily_watch_limit"]:
        if bili_mode == "companion" and companion.get("available"):
            last = surf.db.get("last_round_at", surf.db.get("last_plan_started", 0))
            if not surf_data["running"] and sum(row["status"] == "done" for row in rounds) < surf_cfg["rounds_per_day"]:
                planned = _earliest(ts, last, surf_cfg["min_gap_minutes"], companion, cooldown,
                                    companion.get("quiet_arcs") or [])
                if planned is not None and planned < end:
                    bili_nodes.append(_node("bili", "next", planned, "pending", "B 站 · 最早可触发窗口"))
        else:
            due = [job["due_at"] for job in rounds if job["status"] == "pending" and job["key"].startswith("plan:")]
            for slot in due:
                planned = _earliest(max(ts, slot), 0, 0, {}, cooldown, fallback)
                if planned is not None and planned < end:
                    bili_nodes.append(_node("bili", f"plan-{int(slot)}", planned, "pending", "B 站计划巡游"))
    account = surf._account_hash()
    for idx, job in enumerate(jobs):
        payload = job["payload"]
        if (job["kind"] == "verify" and surf_cfg["enabled"] and surf_cfg["verify_enabled"]
                and account and payload.get("account") == account and job["status"] in {"pending", "running"}):
            bili_nodes.append(_node("bili", f"verify-{idx}", max(ts, job["due_at"]), job["status"],
                                    "B 站匿名验评", target=payload.get("bvid", "")))

    tieba_nodes = []
    if dive is not None:
        day = local.date().isoformat()
        entries, rounds_done, last_round, claimed, cooldown = dive.store.clock_activity(day, ts, end)
        completed = [row for row in entries if row["day"] == day and row["status"] in
                     {"sent", "verified_public", "shadowbanned"}]
        for group in _clusters(completed):
            public = sum(row["status"] == "verified_public" for row in group)
            tieba_nodes.append(_node("tieba", "activity", group[0]["ts"], "done", f"贴吧 · {len(group)} 条互动",
                                     len(group), f"公开可见 {public} 条", group[0]["tid"]))
        if tieba.get("round_running"):
            tieba_nodes.append(_node("tieba", "running", max(start, last_round) if last_round >= start else ts,
                                     "running", "贴吧巡游进行中"))
        if tieba.get("enabled", True) and tieba.get("auth_status") == "ok":
            config = dive.config
            if tb_mode == "companion" and tb_companion.get("available"):
                if (not tieba.get("round_running") and tb_schedule["auto_schedule"]
                        and rounds_done < int(config.get("DAILY_ROUNDS_MAX", 8))):
                    planned = _earliest(ts, last_round, int(config.get("MIN_ROUND_GAP_MINUTES", 45)),
                                        tb_companion, cooldown, tb_companion.get("quiet_arcs") or [])
                    if planned is not None and planned < end:
                        tieba_nodes.append(_node("tieba", "next", planned, "pending", "贴吧 · 最早可触发窗口"))
            else:
                awake = set(awake_minutes(config))
                skipped = set(tb_schedule["skipped_round_times"])
                for value in tb_schedule["round_times"]:
                    minute = clock_minute(value)
                    if minute not in awake or value in skipped or f"{day}:{value}" in claimed:
                        continue
                    slot = (midnight + timedelta(minutes=minute)).timestamp()
                    if ts < slot + 6 * 60:
                        tieba_nodes.append(_node("tieba", f"plan-{minute}", max(ts, slot), "pending", "贴吧计划巡游"))
        for row in entries:
            if row["status"] == "sent" and 0 < row["due"] < end:
                tieba_nodes.append(_node("tieba", f"verify-{row['row_id']}", max(ts, row["due"]), "pending",
                                         "贴吧公开验楼", target=row["tid"]))
    douyin = douyin or {}
    watched = [{"ts": at} for at in douyin.get("watched_at", ()) if start <= at <= ts]
    douyin_nodes = [_node("douyin", "watch", group[0]["ts"], "done", f"抖音 · 看过 {len(group)} 条", len(group))
                    for group in _clusters(watched)]
    due = douyin.get("due_at") or 0
    if start <= due < end:
        douyin_nodes.append(_node("douyin", "next", max(ts, due), "pending", "抖音 · 下一轮"))
    return {"now_minute": local.hour * 60 + local.minute, "day": local.date().isoformat(),
            "companion_mode": companion_mode, "companion_status": status, "companion_label": label,
            "quiet_arcs": arcs, "douyin_nodes": douyin_nodes, "bili_nodes": sorted(bili_nodes, key=lambda node: node["minute"]),
            "tieba_nodes": sorted(tieba_nodes, key=lambda node: node["minute"])}
