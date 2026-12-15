"""Collect a generated reaction image using meme_manager's pack APIs."""

import asyncio
import logging
import re
from datetime import datetime, timezone
from hashlib import sha256
from importlib import import_module

from .drawn_gallery import atomic_image
from ..core.host_bridge import find_star
from ..core.tasks import drain, finish_thread
from .mc_bridge import remember
from .media import clean_meme_text, square_meme


logger = logging.getLogger(__name__)
SELF_DRAWN_PACK_ID = 'media-self-drawn-pack'
SELF_DRAWN_PACK_NAME = '自绘表情包'
FALLBACKS = {
    'food': ('givemoney', 'happy'),
    'money': ('givemoney', 'work'),
    'affection': ('like', 'happy'),
    'teasing': ('baka', 'fool', 'happy'),
    'greeting': ('morning', 'happy'),
    'surprised': ('confused', 'happy'),
    'shy': ('affection', 'like', 'happy'),
}
MEME_CATEGORIES = {'happy', 'angry', 'sad', 'confused', 'sleep', 'work', *FALLBACKS}


def _ensure_self_drawn_pack(auto_collect, resolver, pack_id):
    storage = import_module('data.plugins.meme_manager.backend.packs.storage')
    root = auto_collect.PACKS_DIR.resolve()
    pack = root / pack_id
    if pack.resolve() != pack or storage.PACKS_DIR.resolve() != root or resolver.PACKS_DIR.resolve() != root:
        raise ValueError('invalid self-drawn pack path')

    manifest = pack / 'manifest.json'
    metadata = pack / 'memes_data.json'
    if not manifest.is_file() or not metadata.is_file():
        defaults = resolver.DEFAULT_CATEGORY_DESCRIPTIONS
        categories = {name: defaults.get(name) or next(
            (defaults[alias] for alias in FALLBACKS.get(name, ()) if alias in defaults), name)
            for name in sorted(MEME_CATEGORIES)}
        for category in categories:
            directory = pack / 'memes' / category
            if directory.resolve() != directory:
                raise ValueError('invalid self-drawn category path')
            directory.mkdir(parents=True, exist_ok=True)
        if not manifest.is_file():
            storage._save_json(manifest, {
                'schema_version': 1, 'id': pack_id, 'name': SELF_DRAWN_PACK_NAME,
                'version': '1.0.0', 'user_created': True,
                'categories': {name: {'description': text} for name, text in categories.items()},
            })
        if not metadata.is_file():
            storage._save_json(metadata, categories)

    registry = storage._load_registry()
    installed = registry['installed_packs']
    entry = next((item for item in installed if item.get('id') == pack_id), None)
    if entry is None:
        installed.append({
            'id': pack_id, 'name': SELF_DRAWN_PACK_NAME, 'version': '1.0.0',
            'enabled': True, 'installed_at': datetime.now(timezone.utc).isoformat(),
        })
        storage._save_registry(registry)

    selection = storage._load_selection_rules()
    rule = next((rule for rule in reversed(selection['rules']) if rule.get('scope') == 'default'), None)
    if rule is None:
        rule = {'id': 'default', 'scope': 'default', 'pack_id': resolver.DEFAULT_PACK_ID}
        selection['rules'].append(rule)
    changed = False
    for target in selection['rules']:
        if target is not rule and not (target.get('scope') == 'persona' and
                                       target.get('target') in ('default', '_chatui_default_')):
            continue
        ids = resolver._normalize_pack_ids(target.get('pack_ids') or target.get('pack_id'))
        if not ids:
            ids = [resolver.DEFAULT_PACK_ID]
        if not target.get('pack_id'):
            target['pack_id'] = ids[0]
            changed = True
        if pack_id not in ids:
            target['pack_ids'] = [*ids, pack_id]
            changed = True
    if changed:
        storage._save_selection_rules(selection)

    return bool(entry is None or entry.get('enabled', True))


def _save_to_pack(auto_collect, resolver, pack_id, content, digest, category, description, caption):
    categories = [name for name in resolver.load_pack_category_mapping(pack_id)
                  if not name.startswith('_') and name != 'needs_review']
    if not categories:
        return 0
    selected = next((name for name in (category, *FALLBACKS.get(category, ()))
                     if name in categories), categories[0])
    root = auto_collect.PACKS_DIR.resolve()
    pack = root / pack_id
    memes = pack / 'memes'
    destination = memes / selected
    if (pack.parent != root or destination.parent != memes or not pack.is_dir()
            or destination.resolve() != destination):
        raise ValueError('invalid target pack path')
    filename = f'self-drawn-{digest}.png'
    if any(memes.glob(f'*/{filename}')):
        return 0
    destination.mkdir(parents=True, exist_ok=True)
    path = destination / filename
    atomic_image(path, content)
    try:
        auto_collect.save_collected_image_semantic(
            auto_collect.PACKS_DIR / pack_id, path,
            {'category': selected, 'description': description, 'emotions': [selected],
             'caption': description, 'tags': [category], 'visible_text': caption},
            manual_confirmed=True,
        )
    except Exception:
        path.unlink(missing_ok=True)
        raise
    return 1


async def collect_drawn_meme(context, image_bytes: bytes, *, category: str,
                             description: str, meme_text: str = "", pack_id: str = "") -> dict:
    try:
        plugin = await find_star(context, 'meme_manager')
        if plugin is None:
            logger.info('自绘表情包入库跳过（meme_manager 未加载）')
            return {'saved': 0}

        auto_collect = import_module('data.plugins.meme_manager.backend.auto_collect')
        resolver = import_module('data.plugins.meme_manager.backend.packs.resolver')

        tasks = plugin.semantic_task_manager
        content = await asyncio.to_thread(square_meme, image_bytes)
        digest = sha256(content).hexdigest()
        caption = clean_meme_text(meme_text)
        clean_desc = ' '.join(description.split())[:180] or caption or '自绘表情包'
        category = category.strip().lower() if isinstance(category, str) else ''
        category = category if category in MEME_CATEGORIES else 'happy'
    except Exception as error:
        logger.warning('自绘表情包入库准备失败（%s）', type(error).__name__)
        return {'saved': 0}

    if not re.fullmatch(r"[a-z0-9_-]{1,48}-self-drawn-pack", pack_id or ""):
        pack_id = SELF_DRAWN_PACK_ID
    try:
        if not hasattr(plugin, '_runtime_file_lock'):
            plugin._runtime_file_lock = asyncio.Lock()
        async with tasks._lock(pack_id):
            started = False
            try:
                async with plugin._runtime_file_lock:
                    if tasks._external_pack_operations:
                        raise RuntimeError('meme_manager 正在执行文件操作')
                    tasks.begin_external_pack_operation(pack_id, '自绘表情包入库')
                    started = True
                    if not await finish_thread(_ensure_self_drawn_pack, auto_collect, resolver, pack_id):
                        return {'saved': 0}
                # Drain only the in-flight write while holding its lock.
                saved = await drain(asyncio.create_task(tasks._run_blocking(
                    _save_to_pack, auto_collect, resolver, pack_id, content, digest,
                    category, clean_desc, caption,
                )))
            finally:
                if started:
                    tasks.end_external_pack_operation(pack_id)
    except Exception as error:
        logger.warning('自绘表情包入库跳过图包 %s（%s）', pack_id, type(error).__name__)
        return {'saved': 0}
    if saved:
        try:
            await plugin.reload_emotions(sync_filesystem=False)
        except Exception as error:
            logger.warning('自绘表情包已入库，刷新分类失败（%s）', type(error).__name__)
        await remember(context, 'drawn_meme', f'drawn_meme:{digest}', description=clean_desc or category)
    return {'saved': saved}
