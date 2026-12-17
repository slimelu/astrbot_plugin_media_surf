"""Group-level whitelist/blacklist enforcement."""

from __future__ import annotations

from ..core.config import PluginConfig


def is_auto_read_allowed(origin: str, *, config: PluginConfig) -> bool:
    return is_allowed(origin, config=config)


def is_allowed(origin: str, *, config: PluginConfig) -> bool:
    """Return True when the origin is allowed to use the plugin."""

    if not origin or ":GroupMessage:" not in origin:
        return True
    group = origin.partition(":GroupMessage:")[2].split(":", 1)[0]
    groups = getattr(config, "allowed_groups", ())
    if groups and origin not in groups and group not in groups:
        return False
    group_list = getattr(config, "group_list", ())
    if not group_list:
        return True

    matches = group in group_list or origin in group_list
    if config.access_mode == "whitelist":
        return matches
    if config.access_mode == "blacklist":
        return not matches
    return True
