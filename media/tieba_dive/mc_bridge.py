import re

from ..core.host_bridge import archive_highlights, record_highlight


def build_highlight(kind, *, bar='', title='', tid='', description=''):
    if kind == 'drawn_meme':
        detail = ' '.join(description.split())[:16]
        return f'[自绘表情] 新画了一张「{detail}」表情包收进自绘包。' if detail else ''
    if kind not in ('thread', 'tieba_share'):
        return ''
    fragment = re.search(r'(?=[\w\u3400-\u9fff]{0,11}[^\W\d_])[\w\u3400-\u9fff]{2,12}', title) or re.search(r'[^\W\d_]', title)
    if fragment:
        anchor = fragment[0]
    elif re.fullmatch(r'[1-9][0-9]{0,10}', str(tid)):
        anchor = '#' + str(tid)
    else:
        return ''
    title = ' '.join(title.split())[:22]
    bar = ' '.join(bar.split()).removesuffix('吧')
    verb = '发了新帖' if kind == 'thread' else '分享好帖'
    suffix = f'。细聊调 tieba_recall("{anchor}") 查贴吧分库。'
    space = 65 - len(f'[贴吧高光] 在吧{verb}《》{suffix}')
    bar = bar[:max(space - len(title), space // 2)]
    return f'[贴吧高光] 在{bar}吧{verb}《{title[:space-len(bar)]}》{suffix}'


async def clean_expired(context):
    return await archive_highlights(context, 'astrbot_plugin_tieba_dive')


async def remember(context, kind, memory_id, *, bar='', title='', tid='', description=''):
    content = build_highlight(kind, bar=bar, title=title, tid=tid, description=description)
    if not content:
        return False
    drawn = kind == 'drawn_meme'
    metadata = {'highlight_kind': kind, 'query_anchors': ['表情包', '自绘表情包'] if drawn
                else ['贴吧', bar.removesuffix('吧') + '吧', '逛贴吧']}
    if not drawn and tid:
        metadata['tid'] = str(tid)
    return await record_highlight(
        context, content=content, memory_id=memory_id, importance=0.44, session_id='tieba:dive',
        tags=['表情包', 'persona_life'] if drawn else ['tieba', bar, 'persona_life'],
        metadata=metadata,
    )
