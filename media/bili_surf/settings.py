"""Live background settings and local-day scheduling."""

import math
import random
import re
from datetime import datetime, timedelta
from typing import Mapping


DEFAULTS = {
    "enabled": False,
    "provider_id": "",
    "enable_decision_model": True,
    "decision_model": "gemini-decision-2",
    "decision_provider_id": "",
    "popular_max_candidates": 5,
    "watch_provider_id": "",
    "comment_provider_id": "",
    "search_provider_id": "",
    "service_tier": "default",
    "reasoning_effort": "medium",
    "sleep_start": "23:00",
    "sleep_end": "08:30",
    "earliest_start": "09:00",
    "companion_quiet": True,
    "schedule_mode": "companion",
    "manual_times": "09:30, 14:00, 20:00",
    "rounds_per_day": 4,
    "min_gap_minutes": 120,
    "per_round_limit": 5,
    "daily_watch_limit": 20,
    "strategy": "auto_funnel",
    "frame_limit": 8,
    "max_duration_minutes": 35,
    "source_rcmd": True,
    "source_following": True,
    "source_search": True,
    "source_popular": True,
    "chat_topics": False,
    "chat_groups": [],
    "favorite_folder_id": "",
    "special_follow_uids": [],
    "like_enabled": False, "like_min_score": 6.0, "like_daily_limit": 20,
    "favorite_enabled": False, "favorite_min_score": 8.0, "favorite_daily_limit": 10,
    "follow_enabled": False, "follow_min_score": 9.5, "follow_daily_limit": 5,
    "comment_enabled": False, "comment_min_score": 8.0, "comment_daily_limit": 12,
    "verify_enabled": True,
    "reply_enabled": False, "reply_interval_minutes": 30, "reply_daily_limit": 20,
    "dynamic_enabled": False, "dynamic_start": "18:00", "dynamic_end": "22:30", "dynamic_daily_limit": 1,
    "pm_enabled": False, "pm_interval_minutes": 30, "pm_peer_daily_limit": 3, "pm_daily_limit": 15,
    "pm_block_links": True,
    "share_enabled": False, "share_min_score": 8.5, "share_daily_limit": 3,
    "watchlist_callback_enabled": False,
    "owner_umo": "", "owner_user_id": "",
    "prefer_tags": [], "avoid_tags": [], "explore_seeds": [],
    "blocked_words": [], "blocked_uids": [], "extra_prompt": "",
}

LIMITS = {
    "popular_max_candidates": (4, 6),
    "rounds_per_day": (1, 8), "min_gap_minutes": (1, 720), "per_round_limit": (1, 15),
    "daily_watch_limit": (1, 120), "frame_limit": (4, 12), "max_duration_minutes": (1, 240),
}
CHOICES = {
    "service_tier": {"default", "priority", "ultrafast"},
    "reasoning_effort": {"low", "medium", "high"},
    "schedule_mode": {"companion", "floating", "manual"},
    "strategy": {"auto_funnel", "always_visual", "subtitle_only"},
}
CLOCKS = {"sleep_start", "sleep_end", "earliest_start", "dynamic_start", "dynamic_end"}
_TIME = re.compile(r"(?:[01]\d|2[0-3]):[0-5]\d\Z")


def manual_times(value):
    if isinstance(value, str):
        value = re.split(r"[,，\s]+", value.strip())
    return sorted({str(item) for item in value or [] if _TIME.fullmatch(str(item))})


def normalize_settings(values: Mapping | None) -> dict:
    values = values if isinstance(values, Mapping) else {}
    settings = {}
    for key, default in DEFAULTS.items():
        value = values.get(key, default)
        if isinstance(default, bool):
            value = value.strip().lower() in {"1", "yes", "true", "on"} if isinstance(value, str) else bool(value)
        elif isinstance(default, (float, int)):
            low, high = LIMITS.get(key, (0.0, 10.0) if isinstance(default, float) else
                                    (1, 1440) if key.endswith("_interval_minutes") else (0, 200))
            try:
                number = float(value)
                value = type(default)(min(high, max(low, number))) if math.isfinite(number) else default
            except (TypeError, ValueError, OverflowError):
                value = default
        elif isinstance(default, list):
            if isinstance(value, str):
                value = re.split(r"[,，\n]+", value)
            value = value if isinstance(value, (list, tuple)) else []
            value = list(dict.fromkeys(str(v).strip()[:80] for v in value if str(v).strip()))[:100]
        elif key == "manual_times":
            value = ", ".join(manual_times(value)) if isinstance(value, (str, list, tuple)) else default
        else:
            value = str(value or "").strip()[:2000 if key == "extra_prompt" else 160]
            if (key in CHOICES and value not in CHOICES[key]) or (key in CLOCKS and not _TIME.fullmatch(value)):
                value = default
        if key in {"special_follow_uids", "blocked_uids"}:
            value = [item for item in value if item.isascii() and item.isdecimal()]
        elif key == "favorite_folder_id" and not (value.isascii() and value.isdecimal()):
            value = ""
        settings[key] = value
    settings["decision_model"] = settings["decision_model"] or DEFAULTS["decision_model"]
    return settings


def in_window(moment: datetime, start: str, end: str) -> bool:
    clock = moment.strftime("%H:%M")
    if start == end:
        return False
    return start <= clock < end if start < end else clock >= start or clock < end


def before_earliest_start(moment: datetime, earliest_start: str, sleep_start: str = "23:00") -> bool:
    """Return True when local clock is before earliest_start (00:00..earliest_start-1m)."""
    del sleep_start
    if not isinstance(earliest_start, str) or not _TIME.fullmatch(earliest_start):
        return False
    earliest_minutes = int(earliest_start[:2]) * 60 + int(earliest_start[3:])
    if earliest_minutes <= 0:
        return False
    return moment.hour * 60 + moment.minute < earliest_minutes


def schedule_times(moment: datetime, settings: dict) -> list[datetime]:
    day = moment.replace(hour=0, minute=0, second=0, microsecond=0)
    if settings["schedule_mode"] == "manual":
        return [day.replace(hour=int(value[:2]), minute=int(value[3:])) for value in manual_times(settings["manual_times"])]
    earliest = settings.get("earliest_start", "")
    waking = [
        day + timedelta(minutes=i)
        for i in range(1440)
        if not in_window(day + timedelta(minutes=i), settings["sleep_start"], settings["sleep_end"])
        and not before_earliest_start(day + timedelta(minutes=i), earliest, settings["sleep_start"])
    ]
    if not waking:
        return []
    count = settings["rounds_per_day"]
    gap = timedelta(minutes=settings["min_gap_minutes"])
    rng = random.Random(f"{day.date()}:{count}:{gap}:{settings['sleep_start']}:{settings['sleep_end']}:{earliest}")
    latest = []
    for slot in reversed(waking):
        if not latest or latest[-1] - slot >= gap:
            latest.append(slot)
            if len(latest) >= count:
                break
    latest.reverse()
    slots = []
    for number, deadline in enumerate(latest):
        target = waking[min(len(waking) - 1, (2 * number + 1) * len(waking) // (2 * len(latest)))]
        choices = [value for value in waking if value <= deadline and (not slots or value - slots[-1] >= gap)]
        close = sorted(choices, key=lambda value: abs(value - target))
        slots.append(rng.choice(close[:min(45, len(close))]))
    return slots
