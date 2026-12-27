"""Bounded Tieba images and AstrBot image generation."""

import asyncio
import base64
import io
import json
from astrbot.api import logger
import os
import sqlite3
from hashlib import sha256
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import urlsplit

import aiohttp
from PIL import Image, ImageOps

from ..core.llm_client import configured_provider, is_codex_gateway
from ..core.llm_usage import record_usage
from ..core.sqlite import readonly
from ..core.tasks import finish_thread
from .prompts import AVATAR_MEME_HINT, AVATAR_VISUAL_HINT


IMAGE_LIMIT = 5 * 1024 * 1024
INLINE_LIMIT = 4 * ((IMAGE_LIMIT + 2) // 3)
CODEX_IMAGE_LIMIT = 10 * 1024 * 1024
CODEX_INLINE_LIMIT = 4 * ((CODEX_IMAGE_LIMIT + 2) // 3)
IMAGE_HOSTS = {'tiebapic.baidu.com', 'imgsa.baidu.com', 'hiphotos.baidu.com',
               'imgsrc.baidu.com', 'imgse.baidu.com'}


def image_url(value):
    if not isinstance(value, str) or len(value) > 2048:
        return ''
    try:
        url = urlsplit(value)
        if (url.scheme in ('http', 'https') and url.hostname in IMAGE_HOSTS
                and url.netloc.lower() == url.hostname and url.path.startswith('/')):
            return url._replace(scheme='https', fragment='').geturl()
    except ValueError:
        pass
    return ''


def _open_image(data, max_bytes=IMAGE_LIMIT):
    if len(data) > max_bytes:
        raise ValueError('image exceeds byte limit')
    image = Image.open(io.BytesIO(data), formats=('JPEG', 'PNG', 'WEBP', 'GIF'))
    if image.width * image.height > 24_000_000:
        image.close()
        raise ValueError('image exceeds pixel limit')
    return image


def jpeg_dimensions(data):
    with _open_image(data) as image:
        if image.format != 'JPEG' or max(image.size) > 1280:
            raise ValueError('expected bounded JPEG')
        image.verify()
        return image.size


def jpeg(data, *, max_bytes=IMAGE_LIMIT):
    with _open_image(data, max_bytes) as image:
        clean = ImageOps.exif_transpose(image).convert('RGB')
        clean.thumbnail((1280, 1280))
        output = io.BytesIO()
        clean.save(output, 'JPEG', quality=90)
        return output.getvalue()


def square_meme(data, *, max_bytes=IMAGE_LIMIT):
    with _open_image(data, max_bytes) as image:
        clean = ImageOps.exif_transpose(image).convert('RGBA')
        side = min(768, max(clean.size))
        clean.thumbnail((side, side), Image.Resampling.LANCZOS)
        canvas = Image.new('RGB', (side, side), '#fff7e9')
        canvas.paste(clean, ((side - clean.width) // 2, (side - clean.height) // 2), clean)
        output = io.BytesIO()
        canvas.save(output, 'PNG')
        return output.getvalue()


def clean_meme_text(value):
    return ''.join(char for char in value if char.isalnum())[:4] if isinstance(value, str) else ''


def data_url(data):
    return 'data:image/jpeg;base64,' + base64.b64encode(data).decode('ascii')


async def fetch_images(urls):
    async def fetch(session, url):
        try:
            async with session.get(url, allow_redirects=False) as response:
                if response.status != 200 or (response.content_length or 0) > IMAGE_LIMIT:
                    return None
                data = bytearray()
                async for chunk in response.content.iter_chunked(65536):
                    data.extend(chunk)
                    if len(data) > IMAGE_LIMIT:
                        return None
            return data_url(await asyncio.to_thread(jpeg, data))
        except Exception:
            return None

    allowed = list(dict.fromkeys(filter(None, map(image_url, urls))))[:3]
    if not allowed:
        return []
    async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=8), trust_env=False,
                                     cookie_jar=aiohttp.DummyCookieJar()) as session:
        return [result for result in await asyncio.gather(*(fetch(session, url) for url in allowed)) if result]


def _companion_runtime(data_dir):
    if env_dir := os.getenv("MEDIA_SURF_COMPANION_RUNTIME_DIR", "").strip():
        return Path(env_dir)
    base = Path(data_dir) / 'plugin_data' / 'astrbot_plugin_private_companion'
    if base.is_dir():
        for pattern in ('*/installations/main/runtime', '*/installations/*/runtime'):
            found = next((p for p in sorted(base.glob(pattern)) if p.is_dir()), None)
            if found is not None:
                return found
    return None


def _reference_image(raw):
    try:
        with _open_image(raw) as image:
            mime = Image.MIME.get(image.format)
            image.verify()
        if mime in ('image/jpeg', 'image/png', 'image/webp'):
            return f'data:{mime};base64,' + base64.b64encode(raw).decode('ascii')
    except (ValueError, OSError, Image.DecompressionBombError, SyntaxError):
        pass
    return ''


def avatar_reference(data_dir, role=""):
    if not role:
        return ""
    runtime = _companion_runtime(data_dir)
    if runtime is None:
        return ""
    try:
        with readonly(runtime / 'configuration/companion-v2.sqlite3') as db:
            rows = db.execute("""SELECT json_extract(t.target_json, '$.installation_id'),
                       json_extract(t.target_json, '$.bot_id'),
                       json_extract(t.target_json, '$.role_id'),
                       (SELECT v.value_json FROM configuration_values v
                        WHERE v.target_key=t.target_key AND v.field_id='role.profile.avatar_data_url'
                        AND length(v.value_json) <= ?)
                FROM configuration_targets t
                WHERE json_extract(t.target_json, '$.layer')='role'
                  AND json_extract(t.target_json, '$.installation_id') LIKE '%main'
                  AND json_extract(t.target_json, '$.role_id') = ?""",
                              (64 + INLINE_LIMIT, role)).fetchall()
    except sqlite3.Error:
        return ''

    try:
        with readonly(runtime / 'companion-v2.sqlite3') as db:
            for installation_id, bot_id, role_id, _ in rows:
                if role_id != role or not bot_id:
                    continue
                # Companion's role-references.v1 owner uses canonical JSON and SHA-256.
                owner = {'installation_id': installation_id, 'bot_id': bot_id, 'persona_id': role_id}
                encoded = json.dumps(['role-references.v1', owner], sort_keys=True, separators=(',', ':'))
                assets = db.execute("""SELECT a.content_hash, p.content FROM reference_assets a
                    JOIN reference_asset_payloads p USING(owner_key, asset_id)
                    WHERE a.owner_key=? AND a.kind='reference_image' AND a.role='identity'
                      AND a.state='active' AND length(p.content) <= ?
                    ORDER BY a.position, a.updated_at DESC""",
                                    (sha256(encoded.encode()).hexdigest(), IMAGE_LIMIT))
                for digest, raw in assets:
                    if sha256(raw).hexdigest() == digest and (reference := _reference_image(raw)):
                        return reference
    except sqlite3.Error:
        pass

    for *_, value in rows:
        try:
            url = json.loads(value) if value else ''
            if isinstance(url, str) and url.startswith('data:image/'):
                raw = base64.b64decode(url.partition(',')[2], validate=True)
                if reference := _reference_image(raw):
                    return reference
        except ValueError:
            continue
    return ''


async def _draw_companion(data_dir, prompt, images, *, meme, include_self):
    runtime = _companion_runtime(data_dir)
    if runtime is None:
        return None
    path = runtime / 'extensions/image/config.json'
    try:
        output = await finish_thread(path.read_text, encoding='utf-8-sig')
        output = json.loads(output)['native_v2']['output']
    except (OSError, ValueError, KeyError, TypeError):
        return None
    if not isinstance(output, dict) or output.get('enabled') is not True:
        return None

    try:
        from data.plugins.astrbot_plugin_private_companion.astrbot_host.native_extensions.image_native.output_routing import (
            NativeImageError, OutputRoutingBackend,
        )
    except ImportError:
        return None

    # Tieba can use companion's online endpoints without scheduling a companion task.
    operation = 'edit' if images else 'generate'
    routes = output.pop('operation_routes', None)
    order = routes.get(operation) if isinstance(routes, dict) else None
    if isinstance(order, list):
        output['operation_routes'] = {
            operation: [route for route in order if isinstance(route, str) and route.startswith('online:')]
        }
    output['backend'] = 'online_api'
    references = []
    for image in images:
        header, _, encoded = image.partition(',')
        raw = base64.b64decode(encoded, validate=True)
        if header != 'data:image/png;base64':
            # Normalize non-PNG avatars and apply EXIF orientation before upload.
            def as_png(data):
                with _open_image(data) as source:
                    buf = io.BytesIO()
                    ImageOps.exif_transpose(source).convert('RGBA').save(buf, 'PNG')
                    return buf.getvalue()

            raw = await finish_thread(as_png, raw)
        references.append(SimpleNamespace(data=raw, role='identity' if meme or include_self else 'style'))
    invocation = SimpleNamespace(
        operation=operation, envelope={},
        parameters={'aspect_ratio': '1:1'} if meme else {},
        prompt=prompt, negative_prompt='', outfit_prompt_receipt=lambda *_: {},
    )
    backend = OutputRoutingBackend(output, runtime)
    try:
        result = await backend.execute(invocation, references, lambda: None)
    except NativeImageError as error:
        if error.unconfirmed or error.code == 'native_endpoint_rejected':
            raise
        logger.info('陪伴生图不可用，尝试宿主生图（%s）', error.code)
        return None
    return result.images[0]


async def _draw_codex(provider, prompt, images):
    """Use only the selected local client's credentials, never inspect other provider sources."""
    if not is_codex_gateway(provider):
        raise ValueError('local image provider is unavailable')
    client = getattr(provider, "client", None)
    endpoint = str(getattr(client, "base_url", "")).rstrip("/")
    token = getattr(client, "api_key", None)
    if not endpoint.endswith("/v1") or not isinstance(token, str) or not token:
        raise ValueError('local image provider is unavailable')
    payload = {'model': 'codex-image', 'prompt': prompt, 'size': '1024x1024',
               'response_format': 'b64_json'}
    if images:
        payload['image'] = images[0]
    async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=185), trust_env=False,
                                     cookie_jar=aiohttp.DummyCookieJar()) as session:
        async with session.post(endpoint + '/images/generations', json=payload,
                                headers={'Authorization': f'Bearer {token}'}, allow_redirects=False) as response:
            if response.status != 200:
                raise ValueError(f'local Codex image HTTP {response.status}')
            try:
                await response.content.readexactly(CODEX_INLINE_LIMIT + 4096)
            except asyncio.IncompleteReadError as error:
                encoded = json.loads(error.partial)['data'][0]['b64_json']
            else:
                raise ValueError('local Codex image response too large')
    if not isinstance(encoded, str) or len(encoded) > CODEX_INLINE_LIMIT:
        raise ValueError('invalid local Codex image')
    return base64.b64decode(encoded, validate=True)


async def draw(context, prompt, *, provider_id='', fallback_id='', role='', include_self=False, data_dir=None,
               meme=False, meme_text=''):
    images = []
    if meme:
        caption = clean_meme_text(meme_text)
        caption_hint = (f'Include short cute hand-lettered Chinese meme caption "{caption}" cleanly at the top or corner.'
                        if caption else 'No text or letters in the image.')
        prompt += '\n' + AVATAR_MEME_HINT + '\n' + caption_hint
    elif include_self:
        prompt += '\n' + AVATAR_VISUAL_HINT
    if data_dir is not None:
        reference = await finish_thread(avatar_reference, data_dir, **({"role": role} if role else {}))
        if reference:
            images.append(reference)
            if not (meme or include_self):
                prompt += '\nUse the reference only for visual style. Do not include the reference character.'
    convert = square_meme if meme else jpeg
    if data_dir is not None:
        raw = await _draw_companion(data_dir, prompt, images, meme=meme, include_self=include_self)
        if raw is not None:
            return await asyncio.to_thread(convert, raw, max_bytes=CODEX_IMAGE_LIMIT)
    from astrbot.api.message_components import Image as ImageComponent

    try:
        provider = configured_provider(context, provider_id)
        if not callable(getattr(provider, 'text_chat', None)):
            raise ValueError('host image provider is unavailable')
        response = await asyncio.wait_for(
            provider.text_chat(prompt=prompt, image_urls=images, contexts=[], func_tool=None), 90)
        record_usage("TIEBA_IMAGE_GENERATION", response, provider=provider)
        for component in getattr(getattr(response, 'result_chain', None), 'chain', ()) or ():
            if not isinstance(component, ImageComponent):
                continue
            source = component.file or ''
            if source.startswith('base64://') and len(source) <= 9 + INLINE_LIMIT:
                raw = base64.b64decode(source.removeprefix('base64://'), validate=True)
                return await asyncio.to_thread(convert, raw)
        raise ValueError('image provider returned no inline image')
    except Exception as error:
        logger.info('宿主生图不可用，尝试本地 Codex（%s）', type(error).__name__)
    fallback = configured_provider(context, fallback_id)
    raw = await _draw_codex(fallback, prompt, images)
    return await asyncio.to_thread(convert, raw, max_bytes=CODEX_IMAGE_LIMIT)
