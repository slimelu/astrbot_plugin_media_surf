"""Zero-modification sync with `private_companion`'s two bookshelves.

- Short texts (`kind="short"` and <= 200,000 chars): attempts `RoleLifeManagement` `add_text`.
- Long novels (`kind="novel"`): imports into V2-isolated `TogetherRuntime` -> `NovelLibrary`
  and syncs reading progress via `save_progress`.

Never writes directly to `private_companion`'s SQLite database; any missing dependency,
permission mismatch, or runtime error degrades gracefully with structured status.
"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any

from ..core.host_bridge import mobile_target_context, private_api, resolve
from ..core.logging import get_logger

logger = get_logger("MediaSurf/NovelSync")

MAX_COMPANION_SHORT_CHARS = 200_000


def _render_book_txt(title: str, chapters: list[dict[str, Any]]) -> str:
    parts: list[str] = []
    for ch in chapters:
        ch_title = str(ch.get("title") or "").strip()
        body = str(ch.get("content") or "").strip()
        if not body:
            continue
        if ch_title and ch_title != title:
            parts.append(f"{ch_title}\n\n{body}")
        else:
            parts.append(body)
    return "\n\n".join(parts).strip()


def _resolve_together_library(controller: Any, ctx: Any) -> tuple[Any | None, str]:
    """Locate the V2-isolated NovelLibrary for `ctx` via TogetherRuntime without modifying companion."""
    registry = getattr(controller, "native_extensions", None)
    service_fn = getattr(registry, "service", None)
    together = service_fn("together") if callable(service_fn) else None
    if together is None:
        return None, ""
    if not getattr(together, "novel_library_enabled", True):
        return None, ""

    scope = ""
    try:
        from companion_v2.execution.models import encode
        from companion_v2.together.provider import scope_key

        scope = scope_key(json.loads(encode(ctx)))
    except Exception:
        scope = str(getattr(ctx, "key", "") or "")

    if not scope:
        return None, ""

    libraries = getattr(together, "_native_novel_libraries", None)
    if isinstance(libraries, dict) and scope in libraries:
        return libraries[scope], scope

    data_dir = getattr(together, "data_dir", None)
    if data_dir is not None:
        try:
            from companion_v2.together.novel_library import NovelLibrary

            lib = NovelLibrary(
                Path(data_dir) / "native_v2" / "novel_library" / scope,
                max_upload_mb=int(getattr(together, "novel_max_upload_mb", 40) or 40),
            )
            if isinstance(libraries, dict):
                libraries[scope] = lib
            return lib, scope
        except Exception as exc:
            logger.debug("V2 isolated NovelLibrary unavailable (%s)", type(exc).__name__)
    return None, ""


async def sync_short_to_life_shelf(
    context: Any,
    umo: str,
    *,
    book_id: str,
    title: str,
    text: str,
) -> dict[str, Any]:
    """Try syncing a short essay/story (<= 200k chars) to `RoleLifeManagement` via `add_text`."""
    if not context or not umo:
        return {"synced": False, "target": "role_life", "reason": "no_owner_context"}
    clean_text = (text or "").strip()
    if not clean_text or len(clean_text) > MAX_COMPANION_SHORT_CHARS:
        return {"synced": False, "target": "role_life", "reason": "length_out_of_bounds"}

    try:
        async with asyncio.timeout(3):
            resolved = await mobile_target_context(context, umo)
        if not resolved:
            return {"synced": False, "target": "role_life", "reason": "companion_unavailable"}
        session, app, ctx = resolved
        from companion_v2.role_work.life.management import RoleLifeManagement

        manager = RoleLifeManagement(app, ctx)
        operator = getattr(ctx, "actor", None)
        if operator is None:
            return {"synced": False, "target": "role_life", "reason": "no_operator"}
        access = manager.authorize(operator)
        view_token = manager.token(operator, access)
        op_key = f"media-surf-short-{book_id}"
        outcome = await resolve(
            manager.command(
                operator,
                {
                    "action": "add_text",
                    "title": title.strip()[:160],
                    "text": clean_text,
                    "operation_key": op_key,
                    "view_token": view_token,
                },
            )
        )
        if getattr(outcome, "is_success", False):
            data = outcome.unwrap() if callable(getattr(outcome, "unwrap", None)) else {}
            return {
                "synced": True,
                "target": "role_life",
                "operation_key": op_key,
                "activity_ids": (data or {}).get("activity_ids", []),
            }
        failure = getattr(outcome, "failure", None)
        reason = getattr(failure, "code", None) or "command_rejected"
        logger.debug("RoleLife add_text rejected (%s)", reason)
        return {"synced": False, "target": "role_life", "reason": str(reason)}
    except Exception as exc:
        logger.debug("RoleLife short sync degraded (%s)", type(exc).__name__)
        return {"synced": False, "target": "role_life", "reason": type(exc).__name__}


async def sync_novel_to_together_library(
    context: Any,
    umo: str,
    *,
    title: str,
    chapters: list[dict[str, Any]],
    raw_filename: str = "",
    raw_bytes: bytes | None = None,
    chapter_idx_1based: int = 0,
) -> dict[str, Any]:
    """Try importing a long novel into V2 isolated `TogetherRuntime` -> `NovelLibrary`."""
    if not context or not umo:
        return {"synced": False, "target": "together_novel", "reason": "no_owner_context"}
    try:
        async with asyncio.timeout(3):
            resolved = await mobile_target_context(context, umo)
            api = await private_api(context)
        if not resolved or api is None:
            return {"synced": False, "target": "together_novel", "reason": "companion_unavailable"}
        _, _, ctx = resolved
        controller = getattr(api, "controller", None)
        library, scope = _resolve_together_library(controller, ctx)
        if library is None:
            return {"synced": False, "target": "together_novel", "reason": "together_unavailable"}

        if raw_bytes and raw_filename:
            filename = Path(raw_filename).name
            payload = raw_bytes
        else:
            rendered = _render_book_txt(title, chapters)
            if not rendered:
                return {"synced": False, "target": "together_novel", "reason": "empty_content"}
            safe_title = "".join(c for c in title if c not in r'\/:*?"<>|').strip()[:80] or "novel"
            filename = f"{safe_title}.txt"
            payload = rendered.encode("utf-8")

        imported = await asyncio.to_thread(library.import_bytes, filename, payload)
        comp_book_id = str((imported or {}).get("id") or "")
        user_id = str(getattr(getattr(getattr(ctx, "actor", None), "principal", None), "native_account_id", "") or "")
        if comp_book_id and user_id and chapter_idx_1based > 0:
            try:
                await asyncio.to_thread(
                    library.save_progress,
                    user_id,
                    comp_book_id,
                    max(0, int(chapter_idx_1based) - 1),
                    0,
                )
            except Exception as exc:
                logger.debug("Together save_progress degraded (%s)", type(exc).__name__)
        return {
            "synced": bool(comp_book_id),
            "target": "together_novel",
            "scope_key": scope,
            "together_book_id": comp_book_id,
            "user_id": user_id,
        }
    except Exception as exc:
        logger.debug("Together novel sync degraded (%s)", type(exc).__name__)
        return {"synced": False, "target": "together_novel", "reason": type(exc).__name__}


async def sync_progress_to_together(
    context: Any,
    umo: str,
    companion_ref: dict[str, Any],
    *,
    chapter_idx_1based: int,
) -> bool:
    """Update owner's reading progress in Together NovelLibrary with strict scope binding.

    Preserves existing paragraph position if Together is already on the same chapter.
    """
    comp_book_id = str((companion_ref or {}).get("together_book_id") or "")
    if not comp_book_id or not context or not umo or chapter_idx_1based <= 0:
        return False
    expected_scope = str((companion_ref or {}).get("scope_key") or "").strip()
    if not expected_scope:
        return False
    try:
        async with asyncio.timeout(3):
            resolved = await mobile_target_context(context, umo)
            api = await private_api(context)
        if not resolved or api is None:
            return False
        _, _, ctx = resolved
        library, actual_scope = _resolve_together_library(getattr(api, "controller", None), ctx)
        if library is None or not actual_scope or actual_scope != expected_scope:
            return False
        ctx_user_id = str(getattr(getattr(getattr(ctx, "actor", None), "principal", None), "native_account_id", "") or "")
        ref_user_id = str((companion_ref or {}).get("user_id") or "")
        if ref_user_id and ctx_user_id and ref_user_id != ctx_user_id:
            return False
        user_id = ctx_user_id or ref_user_id
        if not user_id:
            return False

        target_chapter_0based = max(0, int(chapter_idx_1based) - 1)
        progress_fn = getattr(library, "progress", None)
        if callable(progress_fn):
            try:
                existing = await asyncio.to_thread(progress_fn, user_id, comp_book_id)
                if (
                    isinstance(existing, dict)
                    and int(existing.get("chapter_index", -1)) == target_chapter_0based
                    and (int(existing.get("paragraph_index") or 0) > 0 or float(existing.get("updated_at") or 0) > 0)
                ):
                    return True
            except Exception:
                pass
        await asyncio.to_thread(library.save_progress, user_id, comp_book_id, target_chapter_0based, 0)
        return True
    except Exception as exc:
        logger.debug("Together progress sync degraded (%s)", type(exc).__name__)
        return False


async def sync_book_to_companion(
    context: Any,
    umo: str,
    *,
    book: dict[str, Any],
    chapters: list[dict[str, Any]],
    raw_filename: str = "",
    raw_bytes: bytes | None = None,
) -> dict[str, Any]:
    """Dispatch book sync to the matching companion bookshelf based on `kind`."""
    kind = book.get("kind", "novel")
    if kind == "short":
        full_text = _render_book_txt(book["title"], chapters)
        if len(full_text) <= MAX_COMPANION_SHORT_CHARS:
            return await sync_short_to_life_shelf(
                context,
                umo,
                book_id=book["book_id"],
                title=book["title"],
                text=full_text,
            )
    return await sync_novel_to_together_library(
        context,
        umo,
        title=book["title"],
        chapters=chapters,
        raw_filename=raw_filename,
        raw_bytes=raw_bytes,
        chapter_idx_1based=int(book.get("user_chapter_idx") or 0),
    )
