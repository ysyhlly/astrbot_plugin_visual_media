"""Shared ingestion and per-piece receipts for the panel and chat splitter."""

from __future__ import annotations

from typing import Any

from ..models import StickerEntry
from .gallery_scope import check_duplicate_group, upload_scope


async def collect_gallery_sticker(library, *, scope_mode: str, origin_scope: str, **fields: Any) -> tuple[StickerEntry, bool]:
    # Review-pool limits also apply to splitter submissions, unlike individual manual uploads.
    if scope_mode == "pending" and fields.get("allow_visual_dup"):
        fields["automatic_pending"] = True
    # The upload form preselects public even for batch retries. Review is a separate action.
    entry, created = await library.collect_sticker(
        scope_mode=scope_mode, origin_scope=origin_scope, promote_pending=False, **fields
    )
    if not created and scope_mode == "group":
        check_duplicate_group(entry, origin_scope)
    elif not created and entry.scope_mode != scope_mode:
        raise ValueError("重复图片的可见范围不同，请在图库中核对原图。")
    return entry, created


async def commit_pieces(library, raw_items, p, *, command=False):
    # Keep the original successful sticker list. Only receipts are positional,
    # including malformed inputs, failed writes and exact duplicates.
    saved: list[dict[str, Any]] = []
    receipts: list[dict[str, Any]] = []
    for idx, raw in enumerate(raw_items):
        if not isinstance(raw, dict):
            receipts.append({"index": idx, "ok": False, "error": "切片格式无效"})
            continue
        b64 = str(raw.get("image_base64") or raw.get("preview_base64") or "").strip()
        if not b64 and not (command and raw.get("image_bytes")):
            receipts.append({"index": idx, "ok": False, "error": "缺少切片图片"})
            continue
        try:
            entry, created = await collect_gallery_sticker(
                library, image_bytes=raw.get("image_bytes") if command else None,
                image_base64=b64,
                category=str(raw.get("category") or p.get("category") or "general"),
                description=str(raw.get("description") or ""),
                overlay_text=str(raw.get("overlay_text") or ""),
                tags=raw.get("tags") if raw.get("tags") is not None else p.get("tags"),
                character=str(raw.get("character") or p.get("character") or ""),
                **(p if command else upload_scope(raw, p)),
                allow_visual_dup=True,
            )
        except ValueError as exc:
            receipts.append({"index": idx, "ok": False, "error": str(exc)[:160] or "待审核池已满或切片无法入库，请检查剩余容量。"})
            continue
        except Exception:
            # Do not expose file paths or database details in a per-piece error.
            receipts.append({"index": idx, "ok": False, "error": "保存失败，请重试"})
            continue
        saved.append(entry.to_dict())
        receipts.append({"index": idx, "ok": True, "created": created, "sticker_id": entry.sticker_id})
    created_count = sum(bool(r.get("created")) for r in receipts)
    return {
        "created_count": created_count, "duplicate_count": len(saved) - created_count,
        "status": "ok", "saved_count": len(saved), "failed_count": len(raw_items) - len(saved),
        "items": saved, "receipts": receipts,
    }
