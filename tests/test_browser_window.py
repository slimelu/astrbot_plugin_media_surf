import asyncio
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, Mock

import pytest

from astrbot_plugin_media_surf import webui
from astrbot_plugin_media_surf.media import browser_qr as qr


async def test_desktop(monkeypatch):
    monkeypatch.setattr(qr, "sys", NS(platform="linux"))
    monkeypatch.delenv("DISPLAY", raising=False)
    monkeypatch.delenv("WAYLAND_DISPLAY", raising=False)
    assert not qr.desktop_available()
    assert (await qr.BrowserQR(None).start("xhs", mode="window"))["phase"] == "no_desktop"
    monkeypatch.setenv("WAYLAND_DISPLAY", "demo")
    assert qr.desktop_available()


@pytest.mark.parametrize("host,chain,allowed", [
    ("::1", [], True), ("127.0.0.1", ["::1, 127.0.0.1"], True),
    ("192.0.2.1", ["127.0.0.1"], False), ("127.0.0.1", ["::1, 192.0.2.1"], False),
])
async def test_window_access(monkeypatch, host, chain, allowed):
    req = NS(client_host=host, headers=NS(getlist=lambda key: chain),
             body=AsyncMock(return_value=b"{}"), json=AsyncMock(return_value={"mode": "window"}))
    monkeypatch.setattr(webui, "request", req)
    monkeypatch.setattr(webui, "_query_param", lambda key, default: default)
    monkeypatch.setattr(webui, "_ok", lambda data, **kw: data)
    monkeypatch.setattr(webui, "error_response", lambda msg, status_code: status_code)
    start = AsyncMock(return_value=200)
    result = await webui.WebUI._browser_action(None, "xhs", start, start=True)
    if allowed:
        start.assert_awaited_once_with("xhs", "", mode="window")
    else:
        assert result == 403
        start.assert_not_awaited()


@pytest.mark.parametrize("site", ["douyin", "xhs"])
@pytest.mark.parametrize("closed", [True, False])
async def test_window_login(monkeypatch, tmp_path, site, closed):
    import sys

    monkeypatch.setitem(sys.modules, "playwright.async_api", NS(async_playwright=Mock()))
    monkeypatch.setattr(qr, "desktop_available", lambda: True)
    monkeypatch.setattr(qr, "_binary", lambda path: "mock")
    monkeypatch.setattr(qr, "asyncio", NS(**{**vars(asyncio), "sleep": AsyncMock()}))
    empty = NS(count=AsyncMock(return_value=0), filter=lambda **kw: NS(count=AsyncMock(return_value=0)))
    page = NS(
        url=qr.URL[site], frames=[], goto=AsyncMock(), is_closed=lambda: closed, on=Mock(),
        locator=lambda *a, **kw: empty,
        evaluate=AsyncMock(return_value={"guest": False, "logged": True, "id": "u1"}),
    )
    key, domain = ("sessionid", "douyin.com") if site == "douyin" else ("web_session", "xiaohongshu.com")
    rows = [dict(name=key, domain=domain, path="/", value="demo")]
    ctx = NS(
        pages=[page], close=AsyncMock(), on=Mock(), remove_listener=Mock(),
        browser=NS(is_connected=lambda: True),
        cookies=AsyncMock(side_effect=[[], [], rows, rows]),
    )
    browser = NS(new_context=AsyncMock(return_value=ctx), close=AsyncMock())
    chromium = NS(launch=AsyncMock(return_value=browser), launch_persistent_context=AsyncMock(return_value=ctx))
    monkeypatch.setattr(qr, "_driver", AsyncMock(return_value=NS(chromium=chromium)))
    dy = NS(root=tmp_path, lock=asyncio.Lock())
    source = Mock(logged_in=Mock(return_value=True))
    login = qr.BrowserQR(NS(data_dir=tmp_path, douyin_surf=dy, xhs=NS(source=source)))
    assert (await login.start(site, "1", mode="window"))["mode"] == "window"
    await asyncio.wait_for(login.sessions[site]["task"], 2)
    assert login.poll(site, "1")["phase"] == ("closed" if closed else "confirmed")
    launch = chromium.launch if site == "xhs" else chromium.launch_persistent_context
    assert launch.await_args.kwargs["headless"] is False
    ctx.close.assert_awaited_once()
    if site == "xhs":
        browser.close.assert_awaited_once()
    if site == "xhs" and not closed:
        source.save_cookies.assert_called_once_with(rows, qr=True)
    else:
        source.save_cookies.assert_not_called()
    assert (tmp_path / "douyin_login.ok").exists() == (site == "douyin" and not closed)
    await login.close_all()
    assert not login.sessions
