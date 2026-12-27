import asyncio
import base64
from contextlib import asynccontextmanager
from importlib import import_module
from io import BytesIO
from pathlib import Path
from types import SimpleNamespace as NS
from unittest.mock import MagicMock

import pytest
from PIL import Image

package = Path(__file__).resolve().parents[1].name
captions = import_module(f"{package}.media.group_captions")
douyin = import_module(f"{package}.media.douyin")
media_io = import_module(f"{package}.media.media_io")
xhs = import_module(f"{package}.media.xhs_source")


def photo(fmt="PNG", width=1400):
    out = BytesIO()
    extra = {}
    if fmt in ("MPO", "GIF"):
        extra = dict(save_all=True, append_images=[Image.new("RGB", (width, 40), "blue")])
    Image.new("RGB", (width, 40), "red").save(out, fmt, **extra)
    return out.getvalue()


def decoded(url):
    return Image.open(BytesIO(base64.b64decode(url.split(",", 1)[1])))


@pytest.mark.parametrize("fmt", ["MPO", "GIF", "BMP", "PNG", "JPEG", "WEBP"])
def test_first_frame(fmt):
    raw = photo(fmt)
    if fmt == "MPO":
        assert Image.open(BytesIO(raw)).format == "MPO"
    url = "base64://" + base64.b64encode(raw).decode()
    with decoded(captions._caption_input(url)) as img:
        assert img.format == "JPEG" and img.width <= 1024 and img.getpixel((0, 0))[0] > 220


@pytest.mark.parametrize("has_local", [True, False])
def test_system_cache_with_redirected_temp(tmp_path, monkeypatch, has_local):
    root = tmp_path / "AstrBot/data/tmp"
    root.mkdir(parents=True)
    monkeypatch.setattr(captions, "get_astrbot_temp_path", lambda: str(root))
    local = tmp_path / "Local"
    if has_local:
        monkeypatch.setenv("LOCALAPPDATA", str(local))
        temp, system = root, local / "Temp"
    else:
        monkeypatch.delenv("LOCALAPPDATA", raising=False)
        temp = system = tmp_path / "portable"
    monkeypatch.setenv("TEMP", str(temp))
    monkeypatch.setattr(captions.tempfile, "tempdir", str(temp))
    for name in ("media-stage", "onebot-stream"):
        path = system / name / "photo.png"
        path.parent.mkdir(parents=True)
        path.write_bytes(photo(width=60))
        assert captions._caption_input(path.as_uri()) == path.as_uri()
        assert not captions._caption_input(str(path.parent / ".." / name / path.name))


def test_cache_roots_and_size_limits(tmp_path, monkeypatch):
    root = tmp_path / "AstrBot/data/temp"
    monkeypatch.setattr(captions, "get_astrbot_temp_path", lambda: str(root))
    monkeypatch.delenv("WECHAT_BRIDGE_DATA_DIR", raising=False)
    bridge_root = tmp_path / "ChatBridge"
    bridge = bridge_root / "data/tmp"
    bridge_root.mkdir(parents=True, exist_ok=True)
    (bridge_root / "config.json").write_text('{"bot_wxid":"wxid_demo","owner_wxids":["wxid_owner"]}', encoding="utf-8")
    for cache in (root, bridge / "inbound_media", bridge / "emoticons", bridge / "outbound_media"):
        cache.mkdir(parents=True)
        path = cache / "photo.bmp"
        path.write_bytes(photo("BMP", 60))
        assert decoded(captions._caption_input(path.as_uri())).format == "JPEG"
    invalid = tmp_path / "OtherApp/tmp/photo.bmp"
    invalid.parent.mkdir(parents=True)
    invalid.write_bytes(photo("BMP", 60))
    assert not captions._caption_input(str(invalid))
    path = root / "wide.png"
    path.write_bytes(photo(width=1400))
    with path.open("ab") as handle:
        handle.truncate(11 * 1024**2)
    assert decoded(captions._caption_input(str(path))).width == 1024
    url = "data:image/png;base64," + base64.b64encode(path.read_bytes()).decode()
    assert decoded(captions._caption_input(url)).width == 1024
    with path.open("ab") as handle:
        handle.truncate(26 * 1024**2)
    assert not captions._caption_input(str(path))
    assert not captions._caption_input(str(tmp_path / "outside.png"))


@pytest.mark.asyncio
async def test_three_serial_captions_and_fourth_rejected():
    provider = MagicMock(spec=captions.Provider)
    provider.get_model.return_value = "vision"
    service = captions.GroupCaptions(NS(get_provider_by_id=lambda _: provider), {})
    event = NS(get_group_id=lambda: "group", get_platform_id=lambda: "chat",
               unified_msg_origin="room", get_platform_name=lambda: "chat", message_obj=NS())
    release = asyncio.Event()
    calls = []

    async def describe(_provider, _model, url, _prompt):
        calls.append(url)
        await release.wait()
        return url

    service._request_caption = describe

    async def request(index):
        return await service.get_image_caption(event, NS(url=f"https://example.org/{index}"), "vision", "read")

    tasks = [asyncio.create_task(request(index)) for index in range(3)]
    await asyncio.sleep(0)
    await asyncio.sleep(0)
    assert await asyncio.wait_for(request(4), 1) is None
    assert len(calls) == 1
    release.set()
    assert await asyncio.gather(*tasks) == calls == [f"https://example.org/{i}" for i in range(3)]
    assert not service._caption_flights


@pytest.mark.asyncio
async def test_public_redirects_and_high_resolution():
    start = "https://cdn.example.org/photo"
    raw = photo("PNG", 2400) + bytes(3 * 1024**2)
    seen = []

    async def chunks(_):
        yield raw

    @asynccontextmanager
    async def get(url, *, allow_redirects):
        assert not allow_redirects
        seen.append(url)
        if redirects:
            yield NS(status=302, headers={"Location": redirects.pop(0)})
        else:
            yield NS(status=200, content_type="image/png", content_length=len(raw), content=NS(iter_chunked=chunks))

    session = NS(get=get)
    redirects = ["/first", "/second", "/third"]
    assert decoded(await xhs._download_image(session, start)).width == 1600
    assert len(seen) == 4
    redirects = ["/one", "/two", "/three", "/four"]
    assert not await xhs._download_image(session, start)
    assert len(seen) == 8
    for target in ("http://127.0.0.1/", "http://[::1]/", "//10.0.0.1/", "http://localhost/"):
        redirects = [target]
        seen.clear()
        assert not await xhs._download_image(session, start) and len(seen) == 1
    assert not await media_io.download_image(session, start, 20)


def test_missing_middle_photo():
    first, third = "https://pic.byteimg.com/a", "https://pic.byteimg.com/c"
    result = douyin._record({"images": [first, {}, third]}, "", "note")
    assert result["images"] == [first, "", third]
