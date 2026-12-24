"""Public sources only. Never derive search terms from an owner session or memory."""
import asyncio
import json
import random
import re
import unicodedata
from urllib.parse import parse_qs

from astrbot.api import logger

from .store import safe_text
from .tieba import HOBBIES, RiskError, bar_key as key, public_directory

BAR_NAME = re.compile(r"[\u4e00-\u9fffA-Za-z0-9_]{1,20}")
UNSAFE = re.compile(
    r"时政|键政|政治|政党|政府|国事|台独|战争|军事|地域|地图炮|南北对立|民族对立|仇恨|"
    r"宗教|基督|佛教|伊斯兰|清真|邪教|色情|情色|成人|福利姬|约炮|黄网|黄图|里番|涩图|"
    r"博彩|赌博|赌钱|赌场|棋牌赢钱|彩票|赌球|网赌|下注|六合彩|交易|买卖|代购|广告|引流|"
    r"刷单|兼职|赚钱|炒币|加群|贷款|返利|网贷|代练|卖号|饭圈|粉圈|互撕|黑粉|打榜|拉踩|撕逼|"
    r"porn|nsfw|casino|betting|r18", re.I)
FORUM_LINK = re.compile(
    r"""(?<![a-z0-9_./:@=-])https?://tieba\.baidu\.com/f/?\?([^\s#<>"'，。！？、）》】)]+)""", re.I)
WARNING = re.compile(r"(?:你的|您的|你发布的|您发布的)(?:回复|帖子|发言).{0,10}已被删除|已被.{0,8}(?:禁言|封禁)|"
                     r"(?:吧务|吧主|管理员|版主).{0,12}(?:警告|禁言|封禁|删贴|删帖|违规|提醒)|"
                     r"警告.{0,6}(?:吧务|吧主)|(?:已被|予以|将被|本吧)(?:禁言|封禁)|违反吧规")
EXPULSION = re.compile(r"滚(?:出|蛋|远点|开|吧|回去|一边去|[！!。]|$)|爬出本吧|赶紧爬|"
                        r"别再来(?:本吧|这里|了)|离开本吧|本吧不欢迎(?:你|ai|机器人)|"
                        r"(?:ai|机器人|人机).{0,5}(?:别来|闭嘴|爬$|不许发言)", re.I)
_AUTOMATION = r"(?:ai|bot|机器人|自动回|人工智能|大模型|脚本|自动发帖)"
NO_AI = re.compile(rf"(?:禁|不得|不许|不准|谢绝|不欢迎|不允许|拒绝|严打|杜绝|勿用).{{0,18}}{_AUTOMATION}|"
                   rf"{_AUTOMATION}.{{0,12}}(?:禁止|删帖|封禁|禁言|不允许|不欢迎|封号|永封)", re.I)


INTEREST_SEEDS = ("摄影", "天文", "观鸟", "园艺", "手工", "模型", "书法", "绘画", "钓鱼", "烘焙")


def excluded_names(names):
    return {key(name) for name in names if isinstance(name, str)}


def allowed(name, excluded, secrets):
    return (isinstance(name, str) and BAR_NAME.fullmatch(name)
            and bool(key(name)) and not UNSAFE.search(name.replace("_", ""))
            and safe_text(name, secrets) == name and not re.search("bduss|stoken|token|apikey|uid", name, re.I)
            and not any(unicodedata.normalize("NFKC", secret).strip().casefold() in name.casefold()
                        for secret in secrets if secret)
            and key(name) not in excluded)


def mentions(text):
    names = [name for name in INTEREST_SEEDS if re.search(rf"(?<![\w]){name}吧(?![\w])", text)]
    for query in FORUM_LINK.findall(text):
        values = parse_qs(query, keep_blank_values=True).get("kw", [])
        if len(values) == 1 and BAR_NAME.fullmatch(values[0]):
            names.append(values[0])
    return names


async def _directory(kind, *args):
    try:
        return await public_directory(kind, *args)
    except (RiskError, TimeoutError) as exc:
        logger.warning("Tieba public %s unavailable (%s)", kind, type(exc).__name__)
        return ([], []) if kind == "hot" else []


async def discover(store, now, references, excluded, secrets, maximum=6):
    try:
        stamp, pairs = json.loads(store.state("roam_classes"))
        pairs = [(p, c) for p, c in pairs if c in HOBBIES.get(p, ()) and 0 <= now - stamp < 604800]
    except (TypeError, ValueError):
        pairs = []
    if not pairs:
        pairs = await _directory("classes")
        if pairs:
            store.save_roam_classes(now, pairs)
    if not pairs:
        pairs = [(p, c) for p, subs in HOBBIES.items() for c in subs]
    park, (hot, topics) = await asyncio.gather(_directory("park", random.choice(pairs)), _directory("hot"))
    # Only explicit links and standalone names from the seed list qualify.
    for title, keyword in topics:
        hot.extend(mentions(title) + mentions(keyword))
    existing = store.roam_bars()
    skip = {r["bar_name"] for r in existing if not allowed(r["bar_name"], excluded, secrets)}
    excluded = excluded | excluded_names(row["bar_name"] for row in existing)
    candidates = {}
    counts = {}

    def collect(source, names, limit):
        pool = {key(name): name for name in names
                if allowed(name, excluded, secrets) and key(name) not in candidates}
        counts[source] = min(limit, len(pool))
        for k in random.sample(sorted(pool), counts[source]):
            candidates[k] = (pool[k], source)

    collect("park", park, 12)
    collect("mention", references, 4)
    collect("hot", hot, 4)
    # Four ordinary rows provide room for one hot row at the global 20% cap.
    eligible = [r for r in existing if r["bar_name"] not in skip and r["state"] in ("candidate", "lurk", "mingle")]
    free = len(eligible) - 5 * sum(row["source"] == "hot" for row in eligible)
    needed = max(maximum - len(eligible), 4 - free) - counts["park"] - counts["mention"]
    if needed > 0:
        collect("seed", INTEREST_SEEDS, needed)
    added = store.seed_roam(candidates.values(), skip=skip) if candidates else 0
    logger.info("Tieba roam park=%d mention=%d hot=%d seed=%d added=%d",
                counts["park"], counts["mention"], counts["hot"], counts.get("seed", 0), added or 0)


def active_threads(info, rows, bar, now):
    if (not info.fid or key(info.name) != key(bar) or info.member_count < 1000
            or UNSAFE.search(" ".join((info.first_class, info.second_class, info.intro)))):
        return []
    fresh = {row["tid"]: row for row in rows if not row["pinned"] and row["title"].strip()
             and 0 <= now - row["last_time"] <= 7 * 86400 and key(row["bar"]) == key(bar)}
    return list(fresh.values()) if len(fresh) >= 5 else []
