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
    r"刷单|兼职|赚钱|炒币|加群|贷款|返利|网贷|代练|卖号|外挂|作弊器|私服|代考|办证|"
    r"饭圈|粉圈|互撕|黑粉|打榜|拉踩|撕逼|"
    r"porn|nsfw|casino|betting|r18", re.I)
# 吧简介中仅对明确的否定规章声明（「严禁/禁止/不允许/谢绝/拒绝 + 广告/交易/买卖/加群/引流」）放行豁免，
# 其余刷单/卖号/返利/外挂/赌博/色情等黑产词一律硬拦截。
_INTRO_RULE_NOUN = r"(?:广告|交易|买卖|加群|引流)"
_INTRO_NEGATED_RULE = re.compile(
    rf"(?:严禁|禁止|不允许|谢绝|拒绝)(?:一切|任何|发|发布|私下|恶意)?{_INTRO_RULE_NOUN}"
    rf"(?:[\s、，,/和与及或]*(?:一切|任何|发|发布|私下|恶意)?{_INTRO_RULE_NOUN})*"
)


def intro_unsafe(first_class="", second_class="", intro=""):
    if UNSAFE.search(f"{first_class or ''} {second_class or ''}"):
        return True
    cleaned_intro = _INTRO_NEGATED_RULE.sub("", str(intro or ""))
    return bool(UNSAFE.search(cleaned_intro))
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


INTEREST_SEEDS = (
    "摄影", "天文", "观鸟", "园艺", "手工", "模型", "书法", "绘画", "钓鱼", "烘焙",
    "多肉", "咖啡", "骑行", "徒步", "露营", "猫咪", "水族", "高达", "乐高", "拼图",
    "胶片", "美食", "吉他", "桌游", "跑步", "羽毛球", "数码", "单机游戏",
)

_MENTION_STOPWORDS = frozenset({
    "本", "贴", "吧", "贴吧", "酒吧", "网吧", "水吧", "书吧", "氧吧", "清吧", "唱吧",
    "这个", "那个", "哪个", "什么", "怎么", "可以", "应该", "可能", "大概", "觉得",
    "感觉", "好像", "似乎", "不是", "就是", "还是", "或者", "真是", "真的", "确实",
    "其实", "不过", "但是", "然后", "所以", "因为", "如果", "虽然", "已经", "还没",
    "一直", "一起", "大家", "我们", "你们", "他们", "自己", "算了", "罢了", "没事",
    "没啥", "不会", "不能", "不要", "不用", "别来", "回家", "睡觉", "休息", "吃饭",
    "上班", "下班", "加油", "开始", "结束", "看看", "试试", "想想", "聊聊", "说说",
    "听听", "等等", "这样", "那样", "还好", "还行", "挺好", "不错", "正常", "一般",
    "无所谓", "差不多", "还可以", "没问题", "先这样", "就这样", "赶紧", "快点",
    "慢慢", "随便", "好不好", "行不行", "对不对", "是不是", "有点", "有些", "太贵",
    "太难", "太慢", "太快", "好慢", "好快", "挺难", "挺贵", "真好", "真香", "真贵",
})
_STRONG_CUES = r"(?:百度贴吧|贴吧|隔壁|可以去|建议去|推荐去|喜欢逛|常逛|关注了|常去|移步)"
_MENTION_CUE_RE = re.compile(
    rf"{_STRONG_CUES}[ \t]*(?:的[ \t]*)?([\u4e00-\u9fffA-Za-z0-9_]{{2,16}})[ \t]*吧(?![务主规友台唧嗒])"
)
_NESTED_CUE_RE = re.compile(rf"{_STRONG_CUES}(?:的)?")
_MENTION_MODAL_TAIL = frozenset("了的着过啊呀嘛呢么吗不吧嘛哦噢哈")


def excluded_names(names):
    return {key(name) for name in names if isinstance(name, str)}


def allowed(name, excluded, secrets):
    return (isinstance(name, str) and BAR_NAME.fullmatch(name)
            and bool(key(name)) and not UNSAFE.search(name.replace("_", ""))
            and safe_text(name, secrets) == name and not re.search("bduss|stoken|token|apikey|uid", name, re.I)
            and not any(unicodedata.normalize("NFKC", secret).strip().casefold() in name.casefold()
                        for secret in secrets if secret)
            and key(name) not in excluded)


def mentions(text, *, excluded=(), secrets=()):
    if not isinstance(text, str) or not text:
        return []
    excluded_set = excluded_names(excluded) if excluded else set()
    found = []
    seen = set()

    def add(raw):
        name = raw.strip()
        if not name or len(name) < 2 or len(name) > 10:
            return
        if name in _MENTION_STOPWORDS or (name + "吧") in _MENTION_STOPWORDS:
            return
        if name[-1] in _MENTION_MODAL_TAIL:
            return
        k = key(name)
        if not k or k in seen:
            return
        if not allowed(name, excluded_set, secrets):
            return
        seen.add(k)
        found.append(name)

    for name in INTEREST_SEEDS:
        if re.search(rf"(?<![\w]){re.escape(name)}[ \t]*吧(?![\w])", text):
            add(name)
    for match in _MENTION_CUE_RE.finditer(text):
        cand = match.group(1).strip()
        if not cand:
            continue
        nested = list(_NESTED_CUE_RE.finditer(cand))
        if nested:
            cand = cand[nested[-1].end():].strip()
        if len(cand) >= 2:
            add(cand)
    for query in FORUM_LINK.findall(text):
        values = parse_qs(query, keep_blank_values=True).get("kw", [])
        if len(values) == 1 and BAR_NAME.fullmatch(values[0]):
            add(values[0])
    return found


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
            or intro_unsafe(info.first_class, info.second_class, info.intro)):
        return []
    candidates = {
        row["tid"]: row
        for row in rows
        if row.get("tid") and not row.get("pinned") and str(row.get("title") or "").strip()
        and key(row.get("bar")) == key(bar)
    }
    fresh = [
        row for row in candidates.values()
        if row.get("last_time") and -300 <= now - row["last_time"] <= 7 * 86400
    ]
    if len(fresh) >= 5:
        return fresh
    timeless = [row for row in candidates.values() if not row.get("last_time")]
    if timeless and len(fresh) + len(timeless) >= 5:
        reply_activity = sum(max(0, int(row.get("reply_count") or 0)) for row in timeless)
        if info.post_count >= 5000 or reply_activity >= 5:
            return fresh + timeless
    return []
