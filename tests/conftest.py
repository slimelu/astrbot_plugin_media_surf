"""Keep paid-read quota tests independent from the host and from one another."""
import logging

import pytest


@pytest.fixture(autouse=True)
def isolated_native_quota(monkeypatch, tmp_path):
    from astrbot_plugin_media_surf.media import native_video
    monkeypatch.setattr(native_video, "get_astrbot_data_path", lambda: str(tmp_path))


@pytest.fixture(autouse=True)
def capture_host_logger(monkeypatch):
    # The host normally stops records before they reach pytest's root handler.
    monkeypatch.setattr(logging.getLogger("astrbot"), "propagate", True)
