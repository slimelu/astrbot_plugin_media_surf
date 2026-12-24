import asyncio
import base64
from contextlib import nullcontext
import hmac
import json
import re
import secrets
import time
from datetime import datetime
from pathlib import Path

from astrbot.api.web import error_response, json_response, request
from astrbot.core.utils.astrbot_path import get_astrbot_temp_path

from ..core.tasks import finish_thread
from . import roam
from .drawn_gallery import DRAWN_ID, DRAW_LIMIT, MEME_LIMIT
from .jobs import CLOCK_TIME, configured_terms
from .qrlogin import QRLogin
from .tieba import read_only_bars
from .store import DAILY_MODEL_LIMIT, day_at, safe_text


PLUGIN = 'astrbot_plugin_media_surf.tieba_dive'
SCHEMA = json.loads((Path(__file__).resolve().parents[2] / '_conf_schema.json').read_text(encoding='utf-8'))['tieba_dive']['items']
SECRETS = {'BDUSS', 'STOKEN'}
LEGACY_KEYS = {'bars': 'BARS', 'provider_id': 'PROVIDER_ID',
               'owner_qq_umo': 'OWNER_QQ_UMO', 'owner_wechat_umo': 'OWNER_WECHAT_UMO'}
HIDDEN = SECRETS | set(LEGACY_KEYS) | {'PRIVATE_TERMS', 'AVATAR_ROLE_ID', 'MEME_PACK_ID', 'OWNER_TIEBA_NAME'}
MASKED_CONFIG = {'OWNER_TIEBA_UID', 'OWNER_QQ_UMO', 'OWNER_WECHAT_UMO'}
ORDERED_TIMES = CLOCK_TIME
SCHEDULE_MODES = {'companion', 'auto', 'fixed'}


def ok(data):
    return json_response({'status': 'ok', 'data': data})


def public_tid(value):
    text = str(value or '')
    return text if re.fullmatch(r'[0-9]{1,24}', text) else ''


def gallery_time(created_at):
    try:
        return datetime.fromisoformat(created_at).strftime('%m-%d %H:%M')
    except ValueError:
        return ''


def valid_setting(key, value):
    if key == 'schedule_mode':
        return isinstance(value, str) and value in SCHEDULE_MODES
    kind = SCHEMA[key]['type']
    if kind == 'bool':
        return type(value) is bool
    if kind == 'int':
        if type(value) is not int or value < 0:
            return False
        if key in {"ROAM_DAILY_REPLY_LIMIT", "ROAM_DAILY_LIKE_LIMIT"}:
            return value <= (12 if key == "ROAM_DAILY_REPLY_LIMIT" else 15)
        if key == 'BREAKER_MINUTES':
            return 1 <= value < 720
        if key in {'NOTICE_POLL_MINUTES', 'MIN_ROUND_GAP_MINUTES', 'DAILY_ROUNDS_MIN', 'DAILY_ROUNDS_MAX'}:
            return 1 <= value <= 1440
        return True
    if kind == 'list':
        return (isinstance(value, list) and all(isinstance(item, str) and item.strip() for item in value)
                and (key != 'FIXED_ROUND_TIMES' or all(ORDERED_TIMES.fullmatch(item) for item in value)))
    return isinstance(value, str) and (key not in {'SLEEP_START', 'SLEEP_END'} or ORDERED_TIMES.fullmatch(value))


class WebUI:
    def __init__(self, plugin):
        self.plugin = plugin
        self._alias_salt = secrets.token_bytes(32)
        self.cache = None
        self.cache_lock = asyncio.Lock()
        self.qr = {'phase': 'waiting', 'account_name': '', 'message': ''}
        self.routes = (
            ('overview', 'GET', self.overview),
            ('feeds', 'GET', self.feeds),
            ('threads', 'GET', self.threads),
            ('actions', 'GET', self.actions),
            ('gallery', 'GET', self.gallery),
            ('gallery/image', 'GET', self.gallery_image),
            ('gallery/delete', 'POST', self.gallery_delete),
            ('peers', 'GET', self.peers),
            ('action/create_thread', 'POST', self.create_thread),
            ('action/run_round', 'POST', self.run_round),
            ('action/reset_breaker', 'POST', self.reset_breaker),
            ('auth/qr_start', 'POST', self.qr_start),
            ('auth/qr_poll', 'GET', self.qr_poll),
            ('roam', 'GET', self.get_roam),
            ('roam', 'POST', self.manage_roam),
            ('bar_rules', 'GET', self.get_bar_rules),
            ('bar_rules', 'POST', self.save_bar_rules),
            ('bar_rules/refresh', 'POST', self.refresh_bar_rules),
            ('config', 'GET', self.get_config),
            ('config', 'POST', self.save_config),
        )

    def setting(self, key):
        return self.plugin.config.get(key, SCHEMA[key]['default'])

    def mask_session(self, value):
        if not value:
            return ''
        digest = hmac.new(self._alias_salt, str(value).encode(), 'sha256').hexdigest()[:8]
        return f'••••-{digest}'

    async def account_details(self, dive):
        async with self.cache_lock:
            if self.plugin.dive is not dive:
                return {}, []
            account = dive.account
            credentials = tuple(dive.store.credentials.items())
            key = (account.get('uid'), account.get('portrait'), credentials)
            if not account or dive.auth_status != 'ok':
                return {}, []
            if self.cache is not None and self.cache[0] == key and self.cache[1] > time.monotonic():
                return self.cache[2:]

            # A failed metadata read leaves the other result available.
            async def fetch():
                return await asyncio.gather(dive.client.profile(account), dive.client.followed_bars(),
                                            return_exceptions=True)

            profile, bars = await self.plugin.start_task(fetch(), 'web_account')
            if self.plugin.dive is not dive or credentials != tuple(dive.store.credentials.items()):
                return {}, []
            profile = profile if isinstance(profile, dict) else {}
            bars = bars if isinstance(bars, list) else []
            self.cache = (key, time.monotonic() + 300, profile, bars)
            return profile, bars

    async def overview(self):
        dive = self.plugin.dive
        if dive is None:
            return error_response('插件尚未就绪', status_code=503)
        profile, bars = await self.account_details(dive)
        if self.plugin.dive is not dive:
            return error_response('插件尚未就绪', status_code=503)
        return ok(await self.summary(dive, profile=profile, bars=bars))

    async def summary(self, dive, *, profile=None, bars=None):
        now = time.time()
        health = await finish_thread(dive.store.health, now, dive.auth_status, dive.limit, persist=False)
        until = float(health['breaker_until'])
        account = {**dive.account, **(profile or {})}
        uid = str(account.get('uid') or '')
        secrets = tuple(dive.store.credentials.values())
        mode = dive.schedule_mode
        companion = await dive.companion_schedule()
        auto = self.setting('enabled') and mode != 'fixed'
        fixed = self.setting('FIXED_ROUND_TIMES') if mode == 'fixed' else []
        plan = await finish_thread(dive.store.daily_plan, now) if auto and companion is None else {}
        companion = companion or {'available': False, 'silent': False, 'busy': False, 'idle_ready': False}
        return {
            'enabled': self.setting('enabled'), 'auth_status': dive.auth_status,
            'can_post': self.setting('enabled') and self.setting('ENABLE_NEW_THREAD') and bool(dive.allowed_bars()),
            'account': {'uid_masked': ('***' + uid[-4:] if len(uid) >= 6 else '***') if uid else '',
                        'name': safe_text(account.get('name'), secrets),
                        'tb_age': safe_text(account.get('tb_age'), secrets),
                        'post_num': account.get('post_num', 0)},
            **({'followed_bars': [{**row, 'name': safe_text(row['name'], secrets),
                                  'level_name': safe_text(row.get('level_name'), secrets)} for row in bars]}
               if bars is not None else {}),
            'breaker': {'active': until > now, 'until': until,
                        'reason': safe_text(health['breaker_reason'], secrets)},
            'round_running': self.plugin.round_running(dive),
            'today': {'day': day_at(now), 'signs': health['daily_signs'],
                      'reads': health['daily_reads'], 'replies': health['daily_replies'],
                      'reply_limit': dive.limit, 'model_calls': health['daily_model_calls'],
                      'model_limit': DAILY_MODEL_LIMIT, 'verified_public': health['today_verified_public'],
                      'shadowbanned': health['today_shadowbanned']},
            'schedule': {'round_times': fixed or plan.get('times', []),
                         'auto_schedule': auto, 'plan_note': safe_text(plan.get('note'), secrets),
                         'schedule_mode': mode, 'companion_state': companion,
                         'skipped_round_times': plan.get('skipped', []),
                         'sleep_start': self.setting('SLEEP_START'), 'sleep_end': self.setting('SLEEP_END'),
                         'read_only_bars': [safe_text(bar, secrets) for bar in dive.read_only_bars()],
                         'bars': [safe_text(bar, secrets) for bar in dive.allowed_bars()]},
        }

    @staticmethod
    def page_args(default, maximum=200):
        args = request.query
        try:
            limit = min(maximum, max(1, int(args.get('limit', default))))
        except (ValueError, TypeError):
            limit = default
        try:
            offset = min(2**63 - 1, max(0, int(args.get('offset', 0))))
        except (ValueError, TypeError):
            offset = 0
        return args, limit, offset

    @staticmethod
    def clean(dive, value):
        terms = (*dive.store.credentials.values(), *configured_terms(dive.config))
        return safe_text(value, terms)

    def public_action(self, dive, row):
        return {**row, 'tid': public_tid(row['tid']), 'is_sub_reply': bool(row['is_sub_reply']),
                'recommended_owner': bool(row['recommended_owner']), 'drawn_url': '',
                'drawn_id': row['drawn_id'] if DRAWN_ID.fullmatch(row['drawn_id']) else '',
                'drawn_kind': row['drawn_kind'] if row['drawn_kind'] in ('meme', 'illustration') else '',
                **{key: self.clean(dive, row[key]) for key in (
                    'bar', 'title', 'content', 'error_detail', 'reply_to_text', 'peer_name')}}

    async def threads(self):
        dive = self.plugin.dive
        if dive is None:
            return error_response('插件尚未就绪', status_code=503)
        args, limit, offset = self.page_args(30, 100)
        day = str(args.get('day') or '')
        cards = await finish_thread(dive.store.thread_page, limit=limit + 1, offset=offset,
                                   query=str(args.get('q') or '')[:120], bar=str(args.get('bar') or '')[:80],
                                   status=str(args.get('status') or '')[:30],
                                   day=day if re.fullmatch(r'\d{4}-\d{2}-\d{2}', day) else '')
        for card in cards[:limit]:
            card['tid'] = public_tid(card['tid'])
            if not re.fullmatch(r'(?:[0-9]+|row-[0-9]+)', card['thread_key']):
                card['thread_key'] = ''
            for key in ('bar', 'title', 'digest_text'):
                card[key] = self.clean(dive, card[key])
            for key in ('is_own_thread', 'recommended_owner', 'has_drawn'):
                card[key] = bool(card[key])
            card['entries'] = [self.public_action(dive, row) for row in card['entries']]
        return ok({'items': cards[:limit], 'has_more': len(cards) > limit})

    async def actions(self):
        dive = self.plugin.dive
        if dive is None:
            return error_response('插件尚未就绪', status_code=503)
        _, limit, offset = self.page_args(50)
        rows = await finish_thread(dive.store.action_page, limit + 1, offset)
        return ok({'items': [self.public_action(dive, row) for row in rows[:limit]], 'has_more': len(rows) > limit})

    async def gallery(self):
        dive = self.plugin.dive
        if dive is None:
            return error_response('插件尚未就绪', status_code=503)
        args, limit, offset = self.page_args(60, 100)
        kind = args.get('kind')
        kind = kind if kind in ('meme', 'illustration') else ''
        rows = await finish_thread(dive.gallery.page, kind, limit + 1, offset)
        items = [{'id': row['id'], 'kind': row['kind'], 'created_at': str(row.get('created_at') or ''),
                  'time_str': gallery_time(str(row.get('created_at') or '')),
                  'thumb_data_url': row['thumb_data_url'],
                  **{key: self.clean(dive, row.get(key)) for key in ('category', 'prompt', 'meme_text')}}
                 for row in rows[:limit]]
        now = time.time()
        return ok({'items': items, 'has_more': len(rows) > limit, 'quota': {
            'draw_today': await finish_thread(dive.store.count, 'draw', now),
            'draw_limit': dive._draw_limit('DAILY_DRAW_LIMIT', DRAW_LIMIT),
            'meme_today': await finish_thread(dive.store.count, 'meme', now),
            'meme_limit': dive._draw_limit('DAILY_MEME_LIMIT', MEME_LIMIT),
        }})

    async def gallery_image(self):
        dive = self.plugin.dive
        if dive is None:
            return error_response('插件尚未就绪', status_code=503)
        code = request.query.get('id', '')
        if not isinstance(code, str) or not DRAWN_ID.fullmatch(code):
            return error_response('画册编号格式不正确')
        data = await finish_thread(dive.gallery.data_url, code)
        return ok({'id': code, 'data_url': data}) if data else error_response('画册图片不存在', status_code=404)

    async def gallery_delete(self):
        dive = self.plugin.dive
        if dive is None:
            return error_response('插件尚未就绪', status_code=503)
        body = await request.json()
        code = body.get('id') if isinstance(body, dict) else None
        if not isinstance(code, str) or not DRAWN_ID.fullmatch(code):
            return error_response('画册编号格式不正确')
        try:
            removed = await finish_thread(dive.gallery.delete, code)
        except (OSError, ValueError):
            return error_response('画册删除失败', status_code=500)
        return ok({'deleted': True, 'id': code}) if removed else error_response('画册图片不存在', status_code=404)

    async def peers(self):
        dive = self.plugin.dive
        if dive is None:
            return error_response('插件尚未就绪', status_code=503)
        args, limit, offset = self.page_args(100)
        rows, total = await finish_thread(dive.store.peer_page, str(args.get('q') or '')[:120], limit, offset)
        items = []
        for row in rows:
            key = row['peer_key']
            if not re.fullmatch(r'[0-9a-f]{16}', key):
                continue
            updated = float(row['updated_at'])
            try:
                recent = json.loads(row['recent_json'])
            except (TypeError, ValueError):
                recent = []
            items.append({
                'peer_key': key, 'meet_count': row['meet_count'], 'last_tid': public_tid(row['last_tid']),
                'updated_at': updated, 'updated_str': datetime.fromtimestamp(updated).strftime('%m-%d %H:%M') if updated else '',
                'recent': [{field: self.clean(dive, item.get(field)) for field in ('day', 'bar', 'title', 'my_reply')}
                           for item in recent if isinstance(item, dict)] if isinstance(recent, list) else [],
                **{field: self.clean(dive, row[field]) for field in ('name', 'prev_name', 'bar', 'impression')},
            })
        return ok({'items': items, 'total': total})

    async def create_thread(self):
        dive = self.plugin.dive
        if dive is None:
            return error_response('插件尚未就绪', status_code=503)
        body = await request.json()
        if not isinstance(body, dict):
            return error_response('发帖内容必须为 JSON 对象')
        raw, title, content, code = (body.get(key, '') for key in ('bar', 'title', 'content', 'drawn_id'))
        if not all(isinstance(value, str) for value in (raw, title, content, code)):
            return error_response('发帖参数格式不正确')
        raw, title, content = raw.strip(), title.strip(), content.strip()
        if dive.is_read_only_bar(raw):
            return error_response("该吧已设为「只逛不发」，无法发新帖")
        bars = dive.allowed_bars()
        bar = raw if raw in bars else next((name for name in bars
             if raw and raw.removesuffix('吧') == name.removesuffix('吧')), '')
        if not bar or not 1 <= len(title) <= 31 or not 1 <= len(content) <= 2000:
            return error_response('请选择已配置的贴吧，并填写符合长度限制的标题和正文')
        if code and not DRAWN_ID.fullmatch(code):
            return error_response('画册编号格式不正确')
        if dive.round.locked():
            return error_response('当前正在巡游中，请稍后再发帖', status_code=409)
        async with dive.round:
            if self.plugin.dive is not dive:
                return error_response('插件尚未就绪', status_code=503)
            result, reason = await dive.publish_thread(bar, title, content, manual=True, drawn_id=code)
        if not result:
            message, status = {
                'unavailable': ('贴吧未就绪或写操作已熔断', 409),
                'quota': ('新主题帖配额或最短间隔限制', 409),
                'invalid': ('标题或正文未通过发帖校验', 400),
                'image': ('画册配图不可用或上传失败', 409),
            }.get(reason, ('未能确认发帖结果', 502))
            return error_response(message, status_code=status)
        return ok({'created': True, 'tid': public_tid(result['tid']), 'pid': public_tid(result.get('pid')),
                   'message': '新主题帖已发布并纳入公开验楼'})

    async def feeds(self):
        dive = self.plugin.dive
        if dive is None:
            return error_response('插件尚未就绪', status_code=503)
        raw_args = request.query

        which = raw_args.get('which', 'all')
        if which not in ('all', 'actions', 'digests'):
            which = 'all'
        try:
            limit = int(raw_args.get('limit', 50))
        except (TypeError, ValueError):
            limit = 50
        try:
            offset = int(raw_args.get('offset', 0))
        except (TypeError, ValueError):
            offset = 0
        data = await finish_thread(dive.store.feeds, which=which, limit=max(1, min(200, limit)), offset=max(0, offset))
        secrets = tuple(dive.store.credentials.values())
        for rows in data.values():
            for row in rows:
                for key in row.keys() & {'text', 'content', 'title', 'bar', 'error_detail'}:
                    row[key] = safe_text(row[key], secrets)
        return ok(data)

    async def get_roam(self):
        dive = self.plugin.dive
        if dive is None:
            return error_response('插件尚未就绪', status_code=503)
        residents = roam.excluded_names(dive.allowed_bars()) | set(dive.read_only_bars())
        configured = roam.excluded_names(self.setting("ROAM_BLOCKED_BARS"))
        bars = []
        for row in dive.store.roam_bars():
            name = row["bar_name"]
            if not roam.allowed(name, residents, dive.prompt_secrets()):
                continue
            public = {k: row[k] for k in ("bar_name", "state", "source", "seen_count", "like_count",
                                          "reply_count", "delete_count", "next_allowed_at", "reason")}
            if roam.key(name) in configured:
                public.update(state="blocked", reason="配置禁入", configured=True)
            bars.append(public)
        return ok({"bars": bars})

    async def manage_roam(self):
        body = await request.json()
        if not isinstance(body, dict) or body.get("action") not in ("promote", "block", "unblock"):
            return error_response("无效操作")
        bar, action = body.get("bar"), body["action"]
        async with self.plugin.lifecycle:
            dive = self.plugin.dive
            if dive is None:
                return error_response('插件尚未就绪', status_code=503)
            if action == "promote" and dive.is_read_only_bar(bar):
                return error_response("该吧已在「只逛不发」名单中，请先移出后再升为常驻")
            row = next((r for r in dive.store.roam_bars() if r["bar_name"] == bar), None)
            residents = roam.excluded_names(dive.allowed_bars()) | set(dive.read_only_bars())
            if not row or not roam.allowed(bar, residents, dive.prompt_secrets()):
                return error_response("未知漫游吧")
            config = self.plugin.config
            restricted = roam.key(bar) in roam.excluded_names(self.setting("ROAM_BLOCKED_BARS"))
            if action == "block":
                await dive.store.run_write(dive.store.block_roam, bar, "手动拉黑")
            elif action == "unblock":
                if restricted:
                    return error_response("请先从配置的禁入名单中移除该吧")
                if not await dive.store.run_write(dive.store.reset_roam, bar):
                    return error_response("该吧未拉黑")
            else:
                if restricted or row["state"] in ("blocked", "cooldown"):
                    return error_response("禁入或冷却中的吧不能升为常驻")
                previous = dict(config)
                config["BARS"] = [*self.setting("BARS"), bar]
                try:
                    config.save_config()
                except Exception:
                    config.clear()
                    config.update(previous)
                    return error_response("保存失败", status_code=500)
                self.cache = None
                await dive.store.run_write(dive.store.reconcile_roam, time.time(),
                                           self.setting("ROAM_MAX_ACTIVE_BARS"), {bar})
            return ok({"bar": bar, "action": action})

    async def get_bar_rules(self):
        dive = self.plugin.dive
        if dive is None:
            return error_response('插件尚未就绪', status_code=503)
        return ok({'bars': [dive.store.bar_rules(bar) for bar in dive.allowed_bars()]})

    async def save_bar_rules(self):
        dive = self.plugin.dive
        if dive is None:
            return error_response('插件尚未就绪', status_code=503)
        body = await request.json()
        bar = body.get('bar') if isinstance(body, dict) else None
        text = body.get('custom_rules') if isinstance(body, dict) else None
        if bar not in dive.allowed_bars() or not isinstance(text, str):
            return error_response('吧名或补充吧规格式不正确')
        dive.store.save_custom_rules(bar, text)
        return ok(dive.store.bar_rules(bar))

    async def refresh_bar_rules(self):
        body = await request.json()
        bar = body.get('bar') if isinstance(body, dict) else None
        dive = self.plugin.dive
        if dive is None:
            return error_response('插件尚未就绪', status_code=503)
        if bar not in dive.allowed_bars():
            return error_response('该吧未配置')
        row = await self.plugin.start_task(dive.refresh_bar_rules(bar, force=True), 'web_refresh_rules')
        if row is None:
            return error_response('置顶吧规刷新失败', status_code=502)
        return ok({**row, 'bars': [dive.store.bar_rules(name) for name in dive.allowed_bars()]})

    async def run_round(self):
        dive = self.plugin.dive
        if dive is None:
            return error_response('插件尚未就绪', status_code=503)
        if dive.auth_status != 'ok' and not dive.read_only_bars():
            return ok({'started': False, 'message': '请先扫码登录贴吧'})
        if not dive.allowed_bars() and not dive.read_only_bars():
            return ok({'started': False, 'message': '请先在设置中添加想逛的贴吧'})
        if self.plugin.round_running(dive):
            return ok({'started': False, 'message': '正在逛贴吧'})
        self.plugin.start_task(dive.run_round(read_bars=True, sign=True, manual=True), 'manual')
        return ok({'started': True, 'message': '已开始巡游'})

    async def reset_breaker(self):
        dive = self.plugin.dive
        if dive is None:
            return error_response('插件尚未就绪', status_code=503)
        dive.store.breaker(0)
        await dive.health()
        return ok({'cleared': True})

    async def qr_start(self):
        dive = self.plugin.dive
        if dive is None:
            return error_response('插件尚未就绪', status_code=503)
        if self.plugin.qr_task is not None and not self.plugin.qr_task.done():
            return error_response('已有二维码等待确认', status_code=409)
        self.qr = {'phase': 'waiting', 'account_name': '', 'message': ''}
        ready = asyncio.get_running_loop().create_future()
        self.plugin.qr_task = self.plugin.start_task(self.web_qr(dive, ready), 'web_qr')
        self.plugin.qr_task.add_done_callback(lambda _: ready.cancel())
        encoded = await ready
        if encoded is None:
            return error_response(self.qr['message'], status_code=502)
        return json_response(
            {'status': 'ok', 'data': {'qr_data_url': 'data:image/png;base64,' + encoded, 'expires_in': 120}},
            headers={'Cache-Control': 'no-store'},
        )

    async def web_qr(self, dive, ready):
        flow = QRLogin(Path(get_astrbot_temp_path()))
        try:
            path = await flow.start()
            if ready.cancelled():
                return
            ready.set_result(base64.b64encode(path.read_bytes()).decode('ascii'))
        except Exception:
            self.qr.update(phase='error', message='二维码获取失败')
            if not ready.done():
                ready.set_result(None)
            return
        finally:
            if ready.cancelled() or not ready.done() or ready.result() is None:
                await flow.close()
        await self.finish_qr(dive, flow)

    async def finish_qr(self, dive, flow):
        try:
            credentials = await flow.wait(lambda: self.qr.update(phase='scanned'))
            identity = await self.plugin.apply_qr_credentials(dive, credentials)
            if identity is None:
                raise ValueError('login unavailable')
            self.cache = None
            self.qr.update(phase='confirmed', account_name=safe_text(identity.get('name'), credentials.values()))
        except TimeoutError:
            self.qr.update(phase='expired', message='二维码已过期')
        except Exception:
            self.qr.update(phase='error', message='扫码登录未确认')
        finally:
            await flow.close()

    async def qr_poll(self):
        return json_response({'status': 'ok', 'data': self.qr}, headers={'Cache-Control': 'no-store'})

    def config_data(self, dive):
        config = {key: self.setting(key) for key in SCHEMA if key not in HIDDEN}
        config['READ_ONLY_BARS'] = list(read_only_bars(self.plugin.config))
        for key in ('OWNER_QQ_UMO', 'OWNER_WECHAT_UMO'):
            config[key] = self.mask_session(config[key])
        config['OWNER_TIEBA_UID'] = '***' if config['OWNER_TIEBA_UID'] else ''
        config['ALLOWED_GROUP_UMOS'] = [self.mask_session(value) for value in config['ALLOWED_GROUP_UMOS']]
        return {**config, 'has_bduss': bool(dive.store.credentials.get('BDUSS'))}

    async def get_config(self):
        dive = self.plugin.dive
        if dive is None:
            return error_response('插件尚未就绪', status_code=503)
        return ok(self.config_data(dive))

    async def save_config(self):
        body = await request.json()
        if not isinstance(body, dict):
            return error_response('配置必须为 JSON 对象')
        changes = {key: value for key, value in body.items() if key in SCHEMA and key not in HIDDEN}
        for old, key in LEGACY_KEYS.items():
            if old in body:
                changes.setdefault(key, body[old])
        for key, value in changes.items():
            if SCHEMA[key]["type"] == "list" and isinstance(value, str):
                changes[key] = [part.strip() for part in re.split(r"[,，、\r\n]", value) if part.strip()]
        if (not all(valid_setting(key, value) for key, value in changes.items())
                or any(key in body and not isinstance(body[key], str) for key in SECRETS)):
            return error_response('配置值格式不正确')
        bduss = body.get('BDUSS', '').strip()
        dive = self.plugin.dive
        if dive is None:
            return error_response('插件尚未就绪', status_code=503)
        if bduss and dive.round.locked():
            return error_response('当前正在巡游中，请稍后再更换账号凭据', status_code=409)
        async with dive.round if bduss else nullcontext():
            async with self.plugin.lifecycle:
                if dive is not self.plugin.dive:
                    return error_response('插件尚未就绪', status_code=503)
                config = self.plugin.config
                if changes.keys() & {'schedule_mode', 'AUTO_SCHEDULE', 'FIXED_ROUND_TIMES'}:
                    mode = changes.get('schedule_mode', self.setting('schedule_mode'))
                    fixed = changes.get('FIXED_ROUND_TIMES', self.setting('FIXED_ROUND_TIMES'))
                    if 'schedule_mode' not in changes and 'AUTO_SCHEDULE' in changes:
                        mode = 'auto' if changes['AUTO_SCHEDULE'] else 'fixed' if fixed else mode
                    if mode == 'fixed' and not fixed:
                        return error_response('固定模式至少需要一个巡游时间点')
                    changes.update(schedule_mode=mode, AUTO_SCHEDULE=mode != 'fixed',
                                   FIXED_ROUND_TIMES=sorted(set(fixed)) if mode == 'fixed' else fixed)
                if changes.keys() & {'DAILY_ROUNDS_MIN', 'DAILY_ROUNDS_MAX'}:
                    lower = changes.get('DAILY_ROUNDS_MIN', self.setting('DAILY_ROUNDS_MIN'))
                    upper = changes.get('DAILY_ROUNDS_MAX', self.setting('DAILY_ROUNDS_MAX'))
                    if lower > upper:
                        return error_response('每日最少轮次不能超过每日最多轮次')
                previous = dict(config)
                displayed = self.config_data(dive)
                for key in MASKED_CONFIG | {'ALLOWED_GROUP_UMOS'}:
                    if key in changes and changes[key] == displayed[key]:
                        del changes[key]
                if 'ALLOWED_GROUP_UMOS' in changes:
                    groups = config.get('ALLOWED_GROUP_UMOS', [])
                    supplied = changes['ALLOWED_GROUP_UMOS']
                    kept = [value for value in groups if self.mask_session(value) in supplied]
                    changes['ALLOWED_GROUP_UMOS'] = list(dict.fromkeys(
                        [*kept, *(value for value in supplied if not value.startswith('••••-'))]))
                if bduss:
                    changes.update(BDUSS=bduss, STOKEN=body.get('STOKEN', '').strip())
                try:
                    config.update(changes)
                    config.save_config()
                    if bduss:
                        dive.store.save_credentials(changes)
                except OSError:
                    config.clear()
                    config.update(previous)
                    try:
                        config.save_config()
                    except OSError:
                        pass
                    return error_response('配置保存失败', status_code=500)
                dive.apply_limits()
                if changes.keys() & {"BARS", "READ_ONLY_BARS", "ROAM_BLOCKED_BARS", "ROAM_MAX_ACTIVE_BARS"}:
                    excluded = dive.roam_excluded()
                    skip = {r["bar_name"] for r in dive.store.roam_bars() if roam.key(r["bar_name"]) in excluded}
                    await dive.store.run_write(dive.store.reconcile_roam, time.time(),
                                               self.setting("ROAM_MAX_ACTIVE_BARS"), skip)
                self.plugin.start_background()
                if bduss or changes.get('enabled') is True:
                    self.cache = None
                    await dive.identify()
                await dive.health()
                return ok(self.config_data(dive))

