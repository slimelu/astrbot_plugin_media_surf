import hashlib
from types import SimpleNamespace

import pytest

from astrbot_plugin_media_surf.media import companion_bridge as bridge


def test_bridge_path_and_platform(tmp_path, monkeypatch):
    raw = (16).to_bytes(4, "big") + b"ftypisom0000"
    path = tmp_path / "tmp/inbound_media" / (hashlib.sha256(raw).hexdigest() + ".mp4")
    path.parent.mkdir(parents=True)
    path.write_bytes(raw)
    event = SimpleNamespace(message_obj=SimpleNamespace(raw_message={"wx_video": {"paths": [str(path)]}}))
    monkeypatch.setenv("WECHAT_BRIDGE_DATA_DIR", str(tmp_path))
    for platform in ("WECHAT", "wechat_lab", "default"):
        event.get_platform_id = lambda: platform
        assert bool(bridge._wx_key(event)) == (platform != "default")
        assert bool(bridge.wechat_video_path(event, path)) == (platform != "default")
    assert bridge._wx_bytes(path, 16) == raw
    path.write_bytes(raw[:-1] + b"1")
    with pytest.raises(ValueError):
        bridge._wx_bytes(path, 16)
    monkeypatch.setenv("WECHAT_BRIDGE_DATA_DIR", str(tmp_path / "elsewhere"))
    assert not bridge._trusted_path(path)
