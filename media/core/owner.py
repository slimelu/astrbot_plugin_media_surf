"""Resolve owner identities for the plugin's private-only media features."""

import json
from collections.abc import Mapping
from pathlib import Path

from astrbot.core.utils.astrbot_path import get_astrbot_config_path


def owner_sessions(config):
    if isinstance(config, Mapping):
        from .config import PluginConfig
        resolved = PluginConfig.from_mapping(config)
        qq, wechat = resolved.owner_qq_umo, resolved.owner_wechat_umo
    else:
        qq = str(getattr(config, "owner_qq_umo", "") or "").strip()
        wechat = str(getattr(config, "owner_wechat_umo", "") or "").strip()
    if qq or wechat or config is not None:
        return qq, wechat
    directory = Path(get_astrbot_config_path())
    for filename in ("astrbot_plugin_media_surf_config.json", "astrbot_plugin_bili_scroll_config.json"):
        try:
            payload = json.loads((directory / filename).read_text(encoding="utf-8-sig"))
            settings = payload.get("access") or payload
            qq = qq or str(settings.get("owner_qq_umo") or settings.get("OWNER_QQ_UMO") or "").strip()
            wechat = wechat or str(settings.get("owner_wechat_umo") or settings.get("OWNER_WECHAT_UMO") or "").strip()
            if qq and wechat:
                return qq, wechat
        except (OSError, ValueError, AttributeError):
            continue
    return qq, wechat


def private_target(umo):
    if not isinstance(umo, str):
        return None
    parts = umo.split(":")
    if (len(parts) == 3 and parts[1] in {"FriendMessage", "PrivateMessage"}
            and all(part and part == part.strip() for part in parts)):
        return parts[0], parts[2]
    return None


def is_owner_private(umo, config, group_id=None, *, configured=(), use_fallback=True):
    return bool(not group_id and private_target(umo)
                and (umo in configured or (use_fallback and umo in owner_sessions(config))))


def tieba_owner_sessions(config, access):
    fallback = owner_sessions(access)
    return tuple(umo for key, alternative in zip(("OWNER_QQ_UMO", "OWNER_WECHAT_UMO"), fallback)
                 if private_target(umo := (alternative or config.get(key) or config.get(key.lower()))))
