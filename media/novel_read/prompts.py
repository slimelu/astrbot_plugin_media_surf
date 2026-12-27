"""Prompts and JSON response parsers for lively, human-like novel & short-essay reading."""

from __future__ import annotations

import json
import re
from typing import Any

NOVEL_SYSTEM = (
    "你是一个平时爱看小说、散文的真实读者，用自然口语记自己的读书小本本。"
    "不要写书评腔、不要像语文课标准答案、不要复述全文。"
    "严格只基于提供的章节正文发表真实感受，不要编造正文里没出现的细节。"
)


def chapter_note_prompt(
    *,
    title: str,
    author: str,
    chapter_idx: int,
    chapter_title: str,
    chapter_text: str,
    prev_impression: str = "",
    prev_notes: list[str] | None = None,
) -> str:
    ctx_parts = []
    if prev_impression:
        ctx_parts.append(f"你之前对这本书的整体印象：{prev_impression}")
    if prev_notes:
        ctx_parts.append("最近几章小本本：\n" + "\n".join(f"- {n}" for n in prev_notes[-3:]))
    ctx_block = ("\n".join(ctx_parts) + "\n\n") if ctx_parts else ""
    author_tag = f"（作者：{author}）" if author else ""
    return (
        f"你刚读完《{title}》{author_tag} 第{chapter_idx}章「{chapter_title}」。\n"
        f"{ctx_block}"
        f"【本章正文】\n{chapter_text}\n\n"
        "请严格输出一个 JSON 对象，不要附加 markdown 代码块或多余解释：\n"
        '{"note": "30到80字的真实情绪 + 1个本章具体细节 + 顺手猜一句后续走向", '
        '"favor_delta": -1或0或1（觉得上头/写得好给1，平平无奇给0，尬/水/劝退给-1）, '
        '"spike_reason": "仅当本章有强烈反转、高能名场面或特别让人忍不住吐槽时填20字以内原因，否则留空字符串", '
        '"source_broken": false, '
        '"broken_reason": ""}\n'
        "【书源质检】若上面正文明显是防盗假章、串成另一本书、严重乱码读不通或广告/域名劫持页，"
        "请不要硬编读后感，直接设 \"source_broken\": true 并在 \"broken_reason\" 中说明原因（20字内），\"note\" 留空字符串。"
    )


def impression_compress_prompt(
    *,
    title: str,
    author: str,
    chapter_idx: int,
    prev_impression: str,
    recent_notes: list[dict[str, Any]],
) -> str:
    lines = [
        f"- 第{n['chapter_idx']}章「{n.get('chapter_title', '')}」（好感{n.get('favor_delta', 0):+d}）：{n['note_text']}"
        for n in recent_notes
    ]
    return (
        f"你把《{title}》{f'（{author}）' if author else ''}读到了第{chapter_idx}章。\n"
        f"旧印象：{prev_impression or '（暂无）'}\n"
        "近期小本本：\n" + "\n".join(lines) + "\n\n"
        "请把到目前为止对这本书的整体印象压缩重写为一段 ≤180 字的自然口语总结"
        "（包含目前剧情推进到哪、喜欢/嫌弃的点、最在意的人物或伏笔）。直接输出纯文本，不要标题和序号。"
    )


def drop_book_prompt(*, title: str, chapter_idx: int, favor_score: int, recent_notes: list[str]) -> str:
    joined = "\n".join(f"- {n}" for n in recent_notes[-3:])
    return (
        f"你追《{title}》看到第{chapter_idx}章，好感分跌到 {favor_score}，决定先弃坑搁置了。\n"
        f"最近吐槽：\n{joined}\n\n"
        "用 1~2 句轻松自然的口语写一条弃坑小本本（≤80字），直接输出纯文本。"
    )


def short_essay_prompt(*, title: str, author: str, text: str) -> str:
    return (
        f"你刚读完短篇/散文《{title}》{f'（{author}）' if author else ''}。\n"
        f"【原文】\n{text}\n\n"
        "请严格输出一个 JSON 对象，不要附加 markdown 代码块：\n"
        '{"note": "1句自然真诚的读后感想（30~70字，像朋友聊天而不是语文赏析）", '
        '"quote": "从上面原文里原封不动摘抄一句最戳中你的原句（≤80字）", '
        '"source_broken": false, '
        '"broken_reason": ""}\n'
        "【书源质检】若上面原文明显是防盗假章、串成另一本书、严重乱码或广告劫持页，"
        "请不要硬编读后感，直接设 \"source_broken\": true 并在 \"broken_reason\" 中说明原因，\"note\" 留空字符串。"
    )


def share_bubble_prompt(
    *,
    title: str,
    event_kind: str,  # "spike" | "finished" | "shelved"
    chapter_idx: int,
    note_text: str,
    quote_text: str = "",
    spike_reason: str = "",
) -> str:
    kind_desc = {
        "spike": f"刚看到《{title}》第{chapter_idx}章，遇到一个特别想吐槽/分享的点（{spike_reason}）",
        "finished": f"刚一口气读完《{title}》",
        "shelved": f"追《{title}》看到第{chapter_idx}章实在看不下去了决定弃坑",
    }.get(event_kind, f"刚看了《{title}》")
    extra = f"\n摘句：{quote_text}" if quote_text else ""
    return (
        f"{kind_desc}。\n你的小本本：{note_text}{extra}\n\n"
        "给主人发一条很自然的私聊短消息（1~2句话，≤90字，克制不刷屏，不要带链接和标题格式）。"
        "直接输出消息正文；如果觉得没什么必要打扰，输出 SKIP。"
    )


def _extract_json_obj(raw: str) -> dict[str, Any] | None:
    text = (raw or "").strip()
    if not text:
        return None
    text = re.sub(r"^```(?:json)?\s*|\s*```$", "", text, flags=re.I | re.S).strip()
    try:
        obj = json.loads(text)
        return obj if isinstance(obj, dict) else None
    except ValueError:
        pass
    m = re.search(r"\{.*\}", text, flags=re.S)
    if m:
        try:
            obj = json.loads(m.group(0))
            return obj if isinstance(obj, dict) else None
        except ValueError:
            return None
    return None


def _parse_bool_flag(value: Any) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        return value.strip().lower() in {"true", "1", "yes"}
    return bool(value)


def parse_chapter_note_response(raw: str) -> dict[str, Any] | None:
    obj = _extract_json_obj(raw)
    if not obj:
        return None
    source_broken = _parse_bool_flag(obj.get("source_broken", False))
    broken_reason = " ".join(str(obj.get("broken_reason") or "").split()).strip()[:80]
    note = " ".join(str(obj.get("note") or "").split()).strip()
    if source_broken:
        return {
            "note": note[:160],
            "favor_delta": 0,
            "spike_reason": "",
            "source_broken": True,
            "broken_reason": broken_reason or "llm_source_broken",
        }
    if not note:
        return None
    try:
        delta = int(obj.get("favor_delta", 0))
    except (TypeError, ValueError):
        delta = 0
    delta = max(-1, min(1, delta))
    spike = " ".join(str(obj.get("spike_reason") or "").split()).strip()[:80]
    return {
        "note": note[:160],
        "favor_delta": delta,
        "spike_reason": spike,
        "source_broken": False,
        "broken_reason": "",
    }


def parse_short_essay_response(raw: str) -> dict[str, Any] | None:
    obj = _extract_json_obj(raw)
    if not obj:
        return None
    source_broken = _parse_bool_flag(obj.get("source_broken", False))
    broken_reason = " ".join(str(obj.get("broken_reason") or "").split()).strip()[:80]
    note = " ".join(str(obj.get("note") or "").split()).strip()
    quote = " ".join(str(obj.get("quote") or "").split()).strip()
    if source_broken:
        return {
            "note": note[:160],
            "quote": "",
            "source_broken": True,
            "broken_reason": broken_reason or "llm_source_broken",
        }
    if not note:
        return None
    return {
        "note": note[:160],
        "quote": quote[:160],
        "source_broken": False,
        "broken_reason": "",
    }
