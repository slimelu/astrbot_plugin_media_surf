"""Public sources only. Never derive search terms from an owner session or memory."""
import asyncio
import json
import random
import re
import unicodedata

from .store import safe_text
from .tieba import HOBBIES, public_directory

UNSAFE = re.compile(
    r"时政|键政|政治|政党|政府|国事|台独|战争|军事|地域|地图炮|南北对立|民族对立|仇恨|"
    r"宗教|基督|佛教|伊斯兰|清真|邪教|色情|情色|成人|福利姬|约炮|黄网|黄图|里番|涩图|"
    r"博彩|赌博|赌钱|赌场|棋牌赢钱|彩票|赌球|网赌|下注|六合彩|交易|买卖|代购|广告|引流|"
    r"刷单|兼职|赚钱|炒币|加群|贷款|返利|网贷|代练|卖号|饭圈|粉圈|互撕|黑粉|打榜|拉踩|撕逼|"
    r"porn|nsfw|casino|betting|r18", re.I)
MENTION = re.compile(r"(?:隔壁\s*|(?:^|[\s，。、《【(（])(?:去|逛|来自|看看|推荐)?)"
                     r"([\u4e00-\u9fffA-Za-z0-9_]{1,16})\s*吧(?=$|[\s，。！？、》】)）！?]|的|里|看|有|也|说)")
WARNING = re.compile(r"(?:吧务|吧主|管理员|版主).{0,12}(?:警告|禁言|封禁|删贴|删帖|违规|提醒)|"
                     r"警告.{0,6}(?:吧务|吧主)|(?:已被|予以|将被|本吧)(?:禁言|封禁)|违反吧规")
EXPULSION = re.compile(r"滚(?:出|蛋|远点|开|吧|回去|一边去|[！!。]|$)|爬出本吧|赶紧爬|"
                        r"别再来(?:本吧|这里|了)|离开本吧|本吧不欢迎(?:你|ai|机器人)|"
                        r"(?:ai|机器人|人机).{0,5}(?:别来|闭嘴|爬$|不许发言)", re.I)
NO_AI = re.compile(r"(?:禁|不得|不准|谢绝|不允许|拒绝|严打|杜绝|勿用).{0,18}(?:ai|机器人|自动回|人工智能|大模型)|"
                   r"(?:ai|机器人|人工智能|自动回).{0,12}(?:禁止|删帖|封禁|禁言|不允许)", re.I)


def key(value):
    return unicodedata.normalize("NFKC", value).strip().casefold()


def excluded_names(names):
    return {alias for name in names if isinstance(name, str)
            for alias in (key(name), key(name).removesuffix("吧"))}


def allowed(name, excluded, secrets):
    return (isinstance(name, str) and re.fullmatch(r"[\u4e00-\u9fffA-Za-z0-9_]{1,20}", name)
            and not UNSAFE.search(key(name).replace("_", ""))
            and safe_text(name, secrets) == name and not re.search("bduss|stoken|token|apikey|uid", name, re.I)
            and not any(key(secret) in key(name) for secret in secrets if secret)
            and key(name) not in excluded)


def mentions(text):
    return [name for name in MENTION.findall(text) if name not in ("贴吧", "这个", "那个", "好", "是", "不")]


async def discover(store, now, references, excluded, secrets):
    try:
        stamp, pairs = json.loads(store.state("roam_classes"))
        pairs = [(p, c) for p, c in pairs if c in HOBBIES.get(p, ()) and 0 <= now - stamp < 604800]
    except (TypeError, ValueError):
        pairs = []
    if not pairs:
        pairs = await public_directory("classes")
        if pairs:
            store.save_roam_classes(now, pairs)
    if not pairs:
        pairs = [(p, c) for p, subs in HOBBIES.items() for c in subs]
    park, (hot, topics) = await asyncio.gather(public_directory("park", random.choice(pairs)),
                                               public_directory("hot"))
    # Only explicit forum mentions, never raw topics or free search terms.
    for title, keyword in topics:
        hot.extend(mentions(title) + mentions(keyword))
    seeds = {}
    for source, names, size in (("park", park, 12), ("mention", references, 4), ("hot", hot, 4)):
        pool = {name for name in names if allowed(name, excluded, secrets) and key(name) not in seeds}
        if source == "hot":
            size = min(size, len(seeds) // 4)
        for name in random.sample(sorted(pool), min(size, len(pool))):
            seeds.setdefault(key(name), (name, source))
    store.seed_roam(seeds.values())


def active_threads(info, rows, bar, now):
    if (not info.fid or key(info.name) != key(bar) or not 1000 <= info.member_count <= 500000
            or UNSAFE.search(" ".join((info.first_class, info.second_class, info.intro)))):
        return []
    fresh = {row["tid"]: row for row in rows if not row["pinned"] and row["title"].strip()
             and 0 <= now - row["last_time"] <= 7 * 86400 and key(row["bar"]) == key(bar)}
    return list(fresh.values()) if len(fresh) >= 5 else []
