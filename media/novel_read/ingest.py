"""Local TXT / Markdown / EPUB parsing and chapter segmentation (stdlib + bs4)."""

from __future__ import annotations

from dataclasses import dataclass
from html import unescape
from html.parser import HTMLParser
from io import BytesIO
from pathlib import Path, PurePosixPath
import re
import zipfile

from bs4 import BeautifulSoup
from defusedxml import ElementTree as ET
from defusedxml.common import DefusedXmlException

from .sources import decode_html_bytes

MAX_BOOK_BYTES = 25 * 1024 * 1024
MAX_EPUB_MEMBERS = 4000
MAX_EPUB_MEMBER_BYTES = 4 * 1024 * 1024
MAX_EPUB_TOTAL_UNCOMPRESSED = 64 * 1024 * 1024
MAX_EPUB_TOTAL_CHARS = 25 * 1024 * 1024
CHUNK_TARGET_CHARS = 3500
SHORT_MAX_CHARS = 25000

_CHAPTER_HEADING_RE = re.compile(
    r"^\s*(?:"
    r"第\s*[零一二两三四五六七八九十百千万〇\d]+\s*[章节回卷集部篇][^\r\n]{0,40}"
    r"|(?:序章|楔子|前言|引子|尾声|番外|后记)[^\r\n]{0,30}"
    r"|(?:Chapter|CHAPTER)\s+\d+[^\r\n]{0,60}"
    r")\s*$",
    re.M,
)
_MD_HEADING_RE = re.compile(r"^\s*#{1,3}\s+([^\r\n]{1,80})\s*$", re.M)

FAMOUS_TITLES: frozenset[str] = frozenset(
    {
        "红楼梦", "西游记", "水浒传", "三国演义", "三体", "活着", "围城", "平凡的世界",
        "百年孤独", "小王子", "1984", "动物农场", "白夜行", "嫌疑人x的献身", "福尔摩斯",
        "哈利波特", "指环王", "魔戒", "沙丘", "月亮与六便士", "追风筝的人", "解忧杂货店",
        "诡秘之主", "庆余年", "凡人修仙传", "道诡异仙", "雪中悍刀行", "诛仙", "斗破苍穹",
        "全职高手", "盗墓笔记", "鬼吹灯", "大奉打更人", "遮天", "完美世界", "一念永恒",
        "斗罗大陆", "神墓", "莽荒纪", "蛊真人", "宿命之环", "剑来", "赘婿", "将夜",
        "间客", "龙族", "默读", "天官赐福", "魔道祖师", "背影", "荷塘月色", "呐喊",
        "彷徨", "朝花夕拾", "骆驼祥子", "茶馆", "边城", "城南旧事", "呼兰河传", "白鹿原",
    }
)


@dataclass(slots=True)
class ParsedBook:
    title: str
    author: str
    kind: str  # "novel" | "short"
    famous: bool
    chapters: list[dict[str, object]]
    total_chars: int


def is_famous_title(title: str) -> bool:
    norm = re.sub(r"[\s《》〈〉「」『』【】()（）·:：\-_]+", "", (title or "").strip()).casefold()
    if not norm:
        return False
    return any(famous.casefold() in norm or norm in famous.casefold() for famous in FAMOUS_TITLES if len(norm) >= 2)


def _normalize_body(text: str) -> str:
    text = text.replace("\r\n", "\n").replace("\r", "\n").replace("\u3000", " ")
    lines = [re.sub(r"[ \t]+", " ", line).strip() for line in text.split("\n")]
    out: list[str] = []
    blank = False
    for line in lines:
        if not line:
            if not blank and out:
                out.append("")
                blank = True
        else:
            out.append(line)
            blank = False
    return "\n".join(out).strip()


# ───────────────────── 0-Token online chapter cleaning & quality check ─────────────────────

_ZERO_WIDTH_RE = re.compile(r"[\u200b-\u200f\u202a-\u202e\u2060-\u206f\ufeff\u00ad\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")
_HTML_SKIP_TAGS = frozenset({"script", "style", "noscript"})
_HTML_BLOCK_TAGS = frozenset(
    {"br", "p", "div", "li", "h1", "h2", "h3", "h4", "h5", "h6", "tr", "section", "article", "blockquote", "hr"}
)


class _ChapterHTMLStripper(HTMLParser):
    """Linear-time stdlib HTML stripper that drops <script>/<style>/<noscript> safely without regex backtracking."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self._skip_stack: list[str] = []
        self._parts: list[str] = []

    def handle_starttag(self, tag: str, attrs) -> None:
        t = tag.lower()
        if t in _HTML_SKIP_TAGS:
            self._skip_stack.append(t)
        elif not self._skip_stack and t in _HTML_BLOCK_TAGS:
            self._parts.append("\n")

    def handle_startendtag(self, tag: str, attrs) -> None:
        t = tag.lower()
        if not self._skip_stack and t in _HTML_BLOCK_TAGS:
            self._parts.append("\n")

    def handle_endtag(self, tag: str) -> None:
        t = tag.lower()
        if t in _HTML_SKIP_TAGS:
            if t in self._skip_stack:
                while self._skip_stack:
                    popped = self._skip_stack.pop()
                    if popped == t:
                        break
        elif not self._skip_stack and t in _HTML_BLOCK_TAGS:
            self._parts.append("\n")

    def handle_data(self, data: str) -> None:
        if not self._skip_stack and data:
            self._parts.append(data)

    def get_text(self) -> str:
        return "".join(self._parts)


def _strip_html_linear(text: str) -> str:
    if "<" not in text:
        return text
    parser = _ChapterHTMLStripper()
    parser.feed(text)
    parser.close()
    return parser.get_text()


_INLINE_WATERMARK_RE = re.compile(
    r"[（(\[【][^）)\]】\n]{0,80}(?:天才[一壹]秒记住|请记住本书首发域名|手机版阅读网址|最新章节请访问|无弹窗小说)[^）)\]】\n]{0,80}[）)\]】]"
)
_AD_PHRASE_LINE_RE = re.compile(
    r"(?:天才[一壹]秒记住|请记住本书首发域名|本书首发域名|记住本站网址|手机版阅读网址|手机阅读地址|"
    r"最新章节请访问|最新章节.{0,12}(?:无弹窗|免费阅读|请访问)|更新速度全网最快|更新最快的小说|"
    r"本章未完[，,。！!]?\s*(?:请)?点击下一页|点击下一页继续阅读|请翻页继续阅读|"
    r"喜欢《?[^》\n]{1,30}》?请大家收藏|请大家收藏本站|加入书签[，, ]*方便下次阅读|"
    r"一秒记住.{0,24}(?:小说网|文学|中文|笔趣|顶点|提供)|"
    r"(?:上一章|下一章|返回目录|加入书架|章节报错).{0,16}(?:上一章|下一章|返回目录|加入书架|投推荐票))",
    re.I,
)
_URL_IN_LINE_RE = re.compile(
    r"(?:https?://\S+|www\.[a-z0-9-]+\.[a-z]{2,}\S*|"
    r"\b[a-z0-9-]{2,}\.(?:com|net|org|cc|la|vip|xyz|top|info|tw|me|icu|app|club|wang|site|cn)\b)",
    re.I,
)
_URL_PROMO_CUE_RE = re.compile(
    r"(?:记住|本站网址|本书首发|首发域名|小说网|免费阅读|无弹窗|笔趣|顶点|文学网|最快更新|最新章节|"
    r"收藏本站|手机版|手机阅读|新地址|最新地址|本站地址|点击下一页|请翻页|上一章|下一章|"
    r"求月票|求推荐票|求订阅|求收藏|书友群|读者群|催更群|请访问|提供在线)",
    re.I,
)
_BEGGING_GROUP_LINE_RE = re.compile(
    r"(?:(?:求|跪求|恳求|大家给点|投点)(?:月票|推荐票|订阅|全订|打赏|收藏|追读|鲜花|评价票|票票)|"
    r"(?:欢迎加入|加入|进|加)(?:书友|读者|粉丝|交流|催更|福利)?\s*(?:QQ|qq|扣扣|微信|企鹅)?\s*群[:：\s]*\d{5,}|"
    r"(?:书友群|读者群|粉丝群|交流群|催更群)[:：\s]*\d{5,}|"
    r"^(?:PS|ps|P\.S\.)[:：\s]+(?:求|感谢|推荐|新书|加更))",
    re.I,
)

_HIJACKED_TOPIC_RE = re.compile(
    r"(?:澳门新葡京|澳门威尼斯人|澳门银河娱乐|太阳城娱乐城|皇冠现金网|线上博彩|真人视讯|体育博彩|"
    r"时时彩|六合彩开奖|棋牌娱乐城|菠菜推广|赌博网站|博彩|娱乐城|真人棋牌|"
    r"色情视频|成人视频在线|国产自拍视频|日韩无码|在线AV|黄色网站|约炮福利|裸聊直播|久久热在线|91porn|草榴社区|无码|裸聊)",
    re.I,
)
_HIJACKED_DOMAIN_RE = re.compile(
    r"\b(?:bet\d+|casino\w*|888\w*|666\w*|999\w*|av\d+|porn\w*|sex\w*)\.(?:com|net|cc|vip|xyz|top|app|tv|me|la)\b",
    re.I,
)
_HIJACKED_INDUCEMENT_RE = re.compile(
    r"(?:注册送彩金|首存送彩金|送彩金|限时福利|点击访问|点击进入|扫码下载|官方网址|备用网址|"
    r"充\d+送\d+|高额返水|提现秒到|免费试玩|在线投注|博彩投注|全网最高赔率|私聊领福利|vip通道)",
    re.I,
)
_MOJIBAKE_TOKEN_RE = re.compile(r"(?:锟斤拷|烫烫烫|屯屯屯)")


def clean_online_chapter_text(text: str) -> str:
    """0-token deterministic cleaner for online novel/essay chapters."""
    if not isinstance(text, str) or not text:
        return ""
    work = _strip_html_linear(text)
    work = unescape(unescape(work))
    work = _ZERO_WIDTH_RE.sub("", work)
    work = work.replace("\r\n", "\n").replace("\r", "\n").replace("\xa0", " ").replace("\u3000", " ")

    kept: list[str] = []
    for raw_line in work.split("\n"):
        line = re.sub(r"[ \t]+", " ", raw_line).strip()
        if not line:
            continue
        line = _INLINE_WATERMARK_RE.sub("", line).strip()
        if not line:
            continue
        if _AD_PHRASE_LINE_RE.search(line):
            continue
        if _URL_IN_LINE_RE.search(line) and (
            _URL_PROMO_CUE_RE.search(line) or _BEGGING_GROUP_LINE_RE.search(line)
        ):
            continue
        if len(line) <= 120 and _BEGGING_GROUP_LINE_RE.search(line):
            continue
        kept.append(line)

    return "\n\n".join(kept).strip()


def _is_normal_prose_char(ch: str) -> bool:
    code = ord(ch)
    if 0x4E00 <= code <= 0x9FFF or 0x3400 <= code <= 0x4DBF:
        return True
    if 0x3001 <= code <= 0x303F or 0x3040 <= code <= 0x30FF:
        return True
    if 0xFF01 <= code <= 0xFF5E:
        return True
    if 0x2010 <= code <= 0x2027 or code == 0x00B7:
        return True
    if ("a" <= ch <= "z") or ("A" <= ch <= "Z") or ("0" <= ch <= "9"):
        return True
    return ch in ".,!?;:'\"()-/[]"


def assess_chapter_quality(text: str, *, is_short: bool = False) -> tuple[bool, str]:
    """Assess cleaned online chapter text for length, garbling, and ad hijacking."""
    cleaned = (text or "").strip()
    if not cleaned:
        return False, "too_short"

    if _HIJACKED_TOPIC_RE.search(cleaned) and (
        _HIJACKED_INDUCEMENT_RE.search(cleaned)
        or _HIJACKED_DOMAIN_RE.search(cleaned)
        or _URL_IN_LINE_RE.search(cleaned)
    ):
        return False, "hijacked_ad"

    compact = re.sub(r"\s+", "", cleaned)
    min_chars = 40 if is_short else 80
    if len(compact) < min_chars:
        return False, "too_short"

    total = len(compact)
    abnormal = sum(1 for ch in compact if not _is_normal_prose_char(ch))
    abnormal += sum(len(m.group(0)) for m in _MOJIBAKE_TOKEN_RE.finditer(compact))
    if total > 0 and (abnormal / total) > 0.35:
        return False, "garbled"

    return True, ""


_PAGE_TOC_TITLE_RE = re.compile(r"^第?\s*\d+\s*页$")
_REVIEW_BODY_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"书友\s*[:：]"),
    re.compile(r"推书君"),
    re.compile(r"评分\s*[:：]"),
    re.compile(r"评语\s*[:：]"),
    re.compile(r"[♥★⭐❤]{3,}"),
    re.compile(r"(?:好评率|综合评分|推荐指数)\s*[:：]?\s*\d"),
    re.compile(r"(?:毒草|干草|粮草|仙草)\s*(?:[:：]|\d+\s*%)"),
)
_FRONT_MATTER_TITLE_RE = re.compile(
    r"^(?:序章|序言|序幕|楔子|引子|前言|自序|简介|内容简介|作品简介|作品相关|"
    r"人物表|人物介绍|设定集|卷首|卷首语|发刊词|上架感言|关于本书|背景介绍|世界观)(?:[\s:：·\-—_、，。!！?？(（\[【]|$)",
    re.I,
)
_VOLUME_PREFIX_RE = re.compile(r"^\s*第\s*[零一二两三四五六七八九十百千万〇\d]+\s*[卷部集册]\s*")
_EXPLICIT_CN_CHAPTER_RE = re.compile(r"第\s*([零一二两三四五六七八九十百千万〇\d]+)\s*[章节回话篇]")
_EXPLICIT_EN_CHAPTER_RE = re.compile(r"(?:^|\b)(?:chapter|ch\.?)\s*(\d{1,5})\b", re.I)
_EXPLICIT_NUM_PREFIX_RE = re.compile(r"^\s*(\d{1,5})(?:\s*[章节回话]|[.、:：\-]|\s+(?=\S))(?![年月日号岁万亿元块米])")
_INGEST_CN_DIGITS: dict[str, int] = {
    "零": 0, "〇": 0, "一": 1, "二": 2, "两": 2, "三": 3, "四": 4,
    "五": 5, "六": 6, "七": 7, "八": 8, "九": 9,
}
_INGEST_CN_UNITS: dict[str, int] = {"十": 10, "百": 100, "千": 1000, "万": 10000}


def _parse_chapter_number(token: str) -> int | None:
    s = (token or "").strip()
    if not s:
        return None
    if s.isdigit():
        return int(s)
    # Direct positional Chinese digits without units (e.g. "八五零" -> 850)
    if len(s) >= 2 and all(ch in _INGEST_CN_DIGITS for ch in s):
        val = 0
        for ch in s:
            val = val * 10 + _INGEST_CN_DIGITS[ch]
        return val
    total = 0
    section = 0
    num = 0
    last_unit = 0
    saw_zero = False
    for ch in s:
        if ch in _INGEST_CN_DIGITS:
            d = _INGEST_CN_DIGITS[ch]
            if d == 0:
                saw_zero = True
            num = d
        elif ch in _INGEST_CN_UNITS:
            unit = _INGEST_CN_UNITS[ch]
            if unit == 10000:
                section = (section + num) * unit
                total += section
                section = 0
            else:
                if num == 0 and unit == 10 and section == 0:
                    num = 1
                section += num * unit
            last_unit = unit
            saw_zero = False
            num = 0
        else:
            return None
    # Handle colloquial trailing digit like "一百五" -> 150, "八百五" -> 850 (when not preceded by 零)
    if num > 0 and not saw_zero and last_unit >= 100:
        num *= last_unit // 10
    return total + section + num


def _extract_explicit_chapter_number(title: str) -> int | None:
    raw = (title or "").strip()
    if not raw or _FRONT_MATTER_TITLE_RE.match(raw):
        return None
    work = _VOLUME_PREFIX_RE.sub("", raw).strip()
    if not work or _FRONT_MATTER_TITLE_RE.match(work):
        return None
    if m := _EXPLICIT_CN_CHAPTER_RE.search(work):
        return _parse_chapter_number(m.group(1))
    if m := _EXPLICIT_EN_CHAPTER_RE.search(work):
        return int(m.group(1))
    if m := _EXPLICIT_NUM_PREFIX_RE.match(work):
        return int(m.group(1))
    return None


def assess_toc_and_first_chapter(
    chapters: list[dict[str, object]] | list[str],
    first_chapter_text: str,
    *,
    is_short: bool = False,
) -> tuple[bool, str]:
    """Joint quality check on TOC + first chapter: reject review pages, truncated TOCs, and bad text."""
    titles: list[str] = []
    for ch in chapters or []:
        if isinstance(ch, dict):
            titles.append(str(ch.get("title") or "").strip())
        else:
            titles.append(str(ch or "").strip())

    # 1) Anti-review-page check via TOC pagination pattern ("第1页", "2页", ...)
    if len(titles) >= 5:
        page_hits = sum(1 for t in titles if _PAGE_TOC_TITLE_RE.fullmatch(t))
        if page_hits / len(titles) >= 0.8:
            return False, "review_page"

    # 2) Anti-review-page check via combined body evidence (>= 2 distinct review markers)
    body_text = (first_chapter_text or "").strip()
    if body_text:
        matched_cues = sum(1 for pat in _REVIEW_BODY_PATTERNS if pat.search(body_text))
        if matched_cues >= 2:
            return False, "review_page"

    # 3) Anti-truncated-TOC check: first explicit chapter number among top 3 entries must be <= 20
    for title in titles[:3]:
        if not title or _FRONT_MATTER_TITLE_RE.match(title):
            continue
        ch_num = _extract_explicit_chapter_number(title)
        if ch_num is not None:
            if ch_num > 20:
                return False, "truncated_toc"
            break

    # 4) Delegate first-chapter text cleanliness/length/garbled/ad check
    return assess_chapter_quality(body_text, is_short=is_short)


def _split_by_paragraphs(text: str, title: str, target_chars: int = CHUNK_TARGET_CHARS) -> list[dict[str, object]]:
    body = _normalize_body(text)
    if not body:
        return []
    if len(body) <= max(target_chars + 1500, 6000):
        return [{"chapter_idx": 1, "title": title or "正文", "content": body}]
    paras = [p.strip() for p in body.split("\n") if p.strip()]
    chapters: list[dict[str, object]] = []
    buf: list[str] = []
    buf_len = 0
    for para in paras:
        if buf and buf_len + len(para) > target_chars:
            idx = len(chapters) + 1
            chapters.append({"chapter_idx": idx, "title": f"第{idx}节", "content": "\n\n".join(buf)})
            buf = [para]
            buf_len = len(para)
        else:
            buf.append(para)
            buf_len += len(para)
    if buf:
        idx = len(chapters) + 1
        chapters.append({"chapter_idx": idx, "title": f"第{idx}节", "content": "\n\n".join(buf)})
    return chapters


def split_plain_text(text: str, *, fallback_title: str = "未命名", markdown: bool = False) -> list[dict[str, object]]:
    """Split TXT/Markdown into chapters by headings, falling back to paragraph chunks."""
    cleaned = _normalize_body(text)
    if not cleaned:
        return []
    pattern = _MD_HEADING_RE if markdown else _CHAPTER_HEADING_RE
    matches = list(pattern.finditer(cleaned))
    if not matches and markdown:
        matches = list(_CHAPTER_HEADING_RE.finditer(cleaned))
    if not matches:
        return _split_by_paragraphs(cleaned, fallback_title)

    chapters: list[dict[str, object]] = []
    preface = cleaned[: matches[0].start()].strip()
    if len(preface) >= 80:
        chapters.append({"chapter_idx": 1, "title": "前言", "content": preface})

    for i, m in enumerate(matches):
        heading = (m.group(1) if markdown and m.lastindex else m.group(0)).strip()[:160]
        start = m.end()
        end = matches[i + 1].start() if i + 1 < len(matches) else len(cleaned)
        body = cleaned[start:end].strip()
        if body:
            chapters.append({"chapter_idx": len(chapters) + 1, "title": heading or f"第{len(chapters) + 1}章", "content": body})

    if not chapters:
        return _split_by_paragraphs(cleaned, fallback_title)
    return chapters


def _safe_zip_path(base_dir: str, href: str) -> str:
    joined = PurePosixPath(base_dir) / href.split("#", 1)[0]
    parts: list[str] = []
    for part in joined.parts:
        if part in ("", "."):
            continue
        if part == "..":
            if parts:
                parts.pop()
            continue
        parts.append(part)
    return "/".join(parts)


def _parse_xml_strict(raw: bytes):
    """Parse EPUB XML strictly via defusedxml (forbids DTD / external entities / XXE)."""
    try:
        return ET.fromstring(raw, forbid_dtd=True, forbid_entities=True, forbid_external=True)
    except DefusedXmlException as exc:
        raise ValueError("EPUB XML 包含不安全的 DTD 或外部实体") from exc


def parse_epub_bytes(data: bytes, *, fallback_title: str = "未命名") -> tuple[str, str, list[dict[str, object]]]:
    """Parse EPUB using stdlib zipfile + defusedxml.ElementTree + bs4 with strict decompression caps."""
    title = fallback_title or "未命名"
    author = ""
    chapters: list[dict[str, object]] = []

    with zipfile.ZipFile(BytesIO(data), "r") as zf:
        infos = zf.infolist()
        if len(infos) > MAX_EPUB_MEMBERS:
            raise ValueError("EPUB 文件条目过多")
        total_uncompressed = sum(info.file_size for info in infos)
        if total_uncompressed > MAX_EPUB_TOTAL_UNCOMPRESSED:
            raise ValueError("EPUB 解压体积超限")

        names = set(zf.namelist())
        total_bytes_read = 0

        def read_member(member_path: str) -> bytes:
            nonlocal total_bytes_read
            info = zf.getinfo(member_path)
            if info.file_size > MAX_EPUB_MEMBER_BYTES:
                raise ValueError("EPUB 单章节体积超限")
            buf = bytearray()
            with zf.open(info, "r") as stream:
                while True:
                    chunk = stream.read(65536)
                    if not chunk:
                        break
                    buf.extend(chunk)
                    total_bytes_read += len(chunk)
                    if len(buf) > MAX_EPUB_MEMBER_BYTES:
                        raise ValueError("EPUB 单章节解压体积超限")
                    if total_bytes_read > MAX_EPUB_TOTAL_UNCOMPRESSED:
                        raise ValueError("EPUB 累计解压体积超限")
            return bytes(buf)

        opf_path = ""
        if "META-INF/container.xml" in names:
            root = _parse_xml_strict(read_member("META-INF/container.xml"))
            for elem in root.iter():
                if elem.tag.endswith("rootfile") and elem.attrib.get("full-path"):
                    opf_path = elem.attrib["full-path"]
                    break
        if not opf_path:
            opf_path = next((n for n in names if n.lower().endswith(".opf")), "")

        spine_paths: list[str] = []
        seen_spine: set[str] = set()
        if opf_path and opf_path in names:
            opf_dir = str(PurePosixPath(opf_path).parent)
            if opf_dir == ".":
                opf_dir = ""
            opf_root = _parse_xml_strict(read_member(opf_path))
            manifest: dict[str, tuple[str, str]] = {}
            for elem in opf_root.iter():
                tag = elem.tag.rsplit("}", 1)[-1].lower()
                if tag == "title" and elem.text and elem.text.strip():
                    title = elem.text.strip()[:160]
                elif tag == "creator" and elem.text and elem.text.strip() and not author:
                    author = elem.text.strip()[:80]
                elif tag == "item" and elem.attrib.get("id") and elem.attrib.get("href"):
                    manifest[elem.attrib["id"]] = (
                        elem.attrib["href"],
                        elem.attrib.get("media-type", ""),
                    )
            for elem in opf_root.iter():
                tag = elem.tag.rsplit("}", 1)[-1].lower()
                if tag == "itemref" and elem.attrib.get("idref") in manifest:
                    href, mtype = manifest[elem.attrib["idref"]]
                    if not mtype or "html" in mtype or "xml" in mtype:
                        resolved = _safe_zip_path(opf_dir, href)
                        # Deduplicate spine entries so a single ZIP member is never expanded repeatedly.
                        if resolved in names and resolved not in seen_spine:
                            seen_spine.add(resolved)
                            spine_paths.append(resolved)

        if not spine_paths:
            spine_paths = sorted(
                n for n in names if n.lower().endswith((".xhtml", ".html", ".htm")) and not n.startswith("__MACOSX/")
            )

        total_text_chars = 0
        for member in spine_paths:
            raw_html = decode_html_bytes(read_member(member))
            soup = BeautifulSoup(raw_html, "lxml")
            for noisy in soup.find_all(["script", "style", "nav"]):
                noisy.decompose()
            heading = ""
            for tag_name in ("h1", "h2", "h3", "title"):
                el = soup.find(tag_name)
                if el and el.get_text(strip=True):
                    heading = el.get_text(" ", strip=True)[:160]
                    break
            body_el = soup.body or soup
            text = _normalize_body(body_el.get_text("\n"))
            if len(text) < 20:
                continue
            total_text_chars += len(text)
            if total_text_chars > MAX_EPUB_TOTAL_CHARS:
                raise ValueError("EPUB 正文总字数超限")
            chapters.append(
                {
                    "chapter_idx": len(chapters) + 1,
                    "title": heading or f"第{len(chapters) + 1}章",
                    "content": text,
                }
            )

    return title, author, chapters


def parse_book_bytes(
    filename: str,
    data: bytes,
    *,
    title_override: str = "",
    author_override: str = "",
    kind_override: str = "",
) -> ParsedBook:
    """Parse TXT / MD / EPUB bytes into a structured ParsedBook."""
    if not data:
        raise ValueError("文件内容为空")
    if len(data) > MAX_BOOK_BYTES:
        raise ValueError(f"文件大小超过上限（{MAX_BOOK_BYTES // 1024 // 1024} MB）")

    safe_name = Path(str(filename or "book.txt")).name
    suffix = Path(safe_name).suffix.lower()
    fallback_title = Path(safe_name).stem[:160] or "未命名"

    if suffix == ".epub":
        title, author, chapters = parse_epub_bytes(data, fallback_title=fallback_title)
    elif suffix in {".txt", ".md", ".markdown"}:
        text = decode_html_bytes(data)
        title = fallback_title
        author = ""
        chapters = split_plain_text(text, fallback_title=fallback_title, markdown=suffix in {".md", ".markdown"})
    else:
        raise ValueError("仅支持 .txt / .md / .epub 文件")

    if not chapters:
        raise ValueError("未能从文件中解析出有效正文")

    final_title = (title_override or title or fallback_title).strip()[:160]
    final_author = (author_override or author).strip()[:80]
    total_chars = sum(len(str(ch["content"])) for ch in chapters)
    if kind_override == "novel":
        kind = "novel"
    else:
        # 仅单章且字数不超短篇阈值走 short；多章散文集或超长文本一律走 novel 逐章节奏
        kind = "short" if (len(chapters) == 1 and total_chars <= SHORT_MAX_CHARS) else "novel"

    return ParsedBook(
        title=final_title,
        author=final_author,
        kind=kind,
        famous=is_famous_title(final_title),
        chapters=chapters,
        total_chars=total_chars,
    )


def parse_book_file(
    path: Path | str,
    *,
    title_override: str = "",
    author_override: str = "",
    kind_override: str = "",
) -> ParsedBook:
    p = Path(path)
    if not p.is_file():
        raise ValueError("文件不存在")
    if p.stat().st_size > MAX_BOOK_BYTES:
        raise ValueError(f"文件大小超过上限（{MAX_BOOK_BYTES // 1024 // 1024} MB）")
    return parse_book_bytes(
        p.name,
        p.read_bytes(),
        title_override=title_override,
        author_override=author_override,
        kind_override=kind_override,
    )
