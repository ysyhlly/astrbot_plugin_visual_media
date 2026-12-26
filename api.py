"""JSON REST API registration under /api/dynamics/visual/* via SDK v2 PanelRouter."""

from __future__ import annotations

import asyncio
import base64
from collections.abc import Callable
from pathlib import Path
from typing import Any

from chat_dynamics.sdk import ExtensionHandle

from .api_studio import register_studio_routes
from .defaults import (
    API_PREFIX,
    DEFAULT_CATEGORIES,
    OFFICIAL_TAB_ID,
    OFFICIAL_TAB_ORDER,
)
from .models import StickerEntry
from .services import (
    GenerationService,
    PromptTemplateService,
    QuotaLimitService,
    StickerLibraryService,
    StickerSplitter,
)
from .services.gallery_pools import inventory, pending_page
from .services.gallery_scope import check_duplicate_group, upload_scope
from .services.sticker_utils import sniff_image_mime
from .store import VisualStore


def _merge_params(
    query: dict[str, Any] | None = None,
    body: dict[str, Any] | None = None,
    extra: dict[str, Any] | None = None,
) -> dict[str, Any]:
    merged: dict[str, Any] = {}
    if isinstance(query, dict):
        merged.update(query)
    if isinstance(body, dict):
        merged.update(body)
    if isinstance(extra, dict):
        merged.update(extra)
    return merged


def _as_bool(value: Any, default: bool = False) -> bool:
    if isinstance(value, bool):
        return value
    if value is None:
        return default
    if isinstance(value, (int, float)):
        return bool(value)
    return str(value).strip().lower() in {"1", "true", "yes", "on"}


def _as_int(value: Any, default: int) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _as_float(value: Any, default: float) -> float:
    if value is None or value == "":
        return default
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


def _validate_image_bytes_param(val: Any) -> bytes | None:
    if val is None:
        return None
    if not isinstance(val, (bytes, bytearray, memoryview)):
        raise ValueError("image_bytes must be raw bytes; send image_base64 over JSON.")
    return bytes(val)


def register_visual_api(
    handle: ExtensionHandle,
    *,
    store: VisualStore,
    library: StickerLibraryService,
    splitter: StickerSplitter,
    generation: GenerationService,
    templates: PromptTemplateService | None = None,
    limits: QuotaLimitService | None = None,
    get_config: Callable[[], dict[str, Any]] | None = None,
    update_config: Callable[[dict[str, Any]], dict[str, Any]] | None = None,
) -> None:
    """Register Visual Workshop official tab and all JSON REST routes."""

    handle.register_official_tab(
        OFFICIAL_TAB_ID,
        "视觉工坊",
        icon="image",
        order=OFFICIAL_TAB_ORDER,
        api_prefix=API_PREFIX,
    )

    async def get_overview(
        query: dict[str, Any] | None = None,
        body: dict[str, Any] | None = None,
        **kwargs: Any,
    ) -> dict[str, Any]:
        _ = _merge_params(query, body, kwargs)
        counts = store.summary_counts()
        counts["templates"] = len(templates.list_templates()) if templates is not None else 0
        counts["quota_rules"] = len(limits.list_state()["rules"]) if limits is not None else 0
        facets = store.facet_counts()
        return {
            "status": "ok",
            "counts": counts,
            "facets": facets,
            "active_image_backend": handle.slots.get_active("visual.image_backend"),
            "categories": list(DEFAULT_CATEGORIES),
            **await asyncio.to_thread(inventory, library),
        }

    async def list_stickers(
        query: dict[str, Any] | None = None,
        body: dict[str, Any] | None = None,
        **kwargs: Any,
    ) -> dict[str, Any]:
        p = _merge_params(query, body, kwargs)
        page = store.list_stickers(
            category=str(p.get("category") or "").strip(),
            character=str(p.get("character") or "").strip(),
            scope_mode=str(p.get("scope_mode") or "").strip(),
            favorite_only=_as_bool(p.get("favorite"), False),
            keyword=str(p.get("q") or "").strip(),
            limit=_as_int(p.get("limit"), 40),
            offset=_as_int(p.get("offset"), 0),
        )
        return {"status": "ok", **page}

    async def _collect_gallery_sticker(*, scope_mode: str, origin_scope: str, **fields: Any) -> tuple[StickerEntry, bool]:
        # The upload form preselects public even for batch retries. Review is a separate action.
        entry, created = await library.collect_sticker(
            scope_mode=scope_mode, origin_scope=origin_scope, promote_pending=False, **fields
        )
        if not created and scope_mode == "group":
            check_duplicate_group(entry, origin_scope)
        elif not created and entry.scope_mode != scope_mode:
            raise ValueError("重复图片的可见范围不同，请在图库中核对原图。")
        return entry, created

    async def upload_sticker(
        query: dict[str, Any] | None = None,
        body: dict[str, Any] | None = None,
        **kwargs: Any,
    ) -> dict[str, Any]:
        p = _merge_params(query, body, kwargs)
        if p.get("file_path"):
            raise ValueError("REST API does not accept raw file_path; send image_base64.")
        entry, created = await _collect_gallery_sticker(
            image_bytes=_validate_image_bytes_param(p.get("image_bytes")),
            image_base64=str(p.get("image_base64") or ""),
            category=str(p.get("category") or "general"),
            description=str(p.get("description") or ""),
            overlay_text=str(p.get("overlay_text") or ""),
            tags=p.get("tags"),
            scenes=p.get("scenes"),
            emotions=p.get("emotions"),
            character=str(p.get("character") or ""),
            **upload_scope(p),
            allow_visual_dup=_as_bool(p.get("allow_visual_dup"), False),
        )
        return {"status": "ok", "created": created, "sticker": entry.to_dict()}

    async def search_stickers(
        query: dict[str, Any] | None = None,
        body: dict[str, Any] | None = None,
        **kwargs: Any,
    ) -> dict[str, Any]:
        p = _merge_params(query, body, kwargs)
        scope_raw = str(p.get("scope_mode") or "").strip()
        scope_modes = (scope_raw,) if scope_raw else ("public", "group")
        limit = max(1, min(50, _as_int(p.get("limit"), 12)))
        offset = max(0, _as_int(p.get("offset"), 0))
        hits, total = await library.search_stickers_page(
            str(p.get("query") or p.get("q") or ""),
            character=str(p.get("character") or "").strip(),
            category=str(p.get("category") or "").strip(),
            favorite_only=_as_bool(p.get("favorite"), False),
            scope_modes=scope_modes,
            scope_key=str(p.get("scope_key") or "").strip(),
            persona_id=str(p.get("persona_id") or "").strip(),
            limit=limit,
            offset=offset,
            use_embeddings=_as_bool(p.get("use_embeddings"), True),
        )
        return {
            "status": "ok", "count": len(hits), "total": total, "limit": limit, "offset": offset,
            "items": [h.to_dict() for h in hits],
        }

    async def update_sticker(
        query: dict[str, Any] | None = None,
        body: dict[str, Any] | None = None,
        **kwargs: Any,
    ) -> dict[str, Any]:
        p = _merge_params(query, body, kwargs)
        sticker_id = str(p.get("sticker_id") or "").strip()
        if not sticker_id:
            raise ValueError("sticker_id is required.")
        entry = await library.update_sticker(sticker_id, p, gallery=True)
        return {"status": "ok", "sticker": entry.to_dict()}

    async def delete_sticker(
        query: dict[str, Any] | None = None,
        body: dict[str, Any] | None = None,
        **kwargs: Any,
    ) -> dict[str, Any]:
        p = _merge_params(query, body, kwargs)
        sticker_id = str(p.get("sticker_id") or "").strip()
        if not sticker_id:
            raise ValueError("sticker_id is required.")
        deleted = library.delete_sticker(sticker_id, remove_file=_as_bool(p.get("remove_file"), True))
        return {"status": "ok", "deleted": deleted, "sticker_id": sticker_id}

    async def batch_upload_stickers(
        query: dict[str, Any] | None = None,
        body: dict[str, Any] | None = None,
        **kwargs: Any,
    ) -> dict[str, Any]:
        p = _merge_params(query, body, kwargs)
        raw_items = p.get("items")
        if not isinstance(raw_items, list) or not raw_items:
            raise ValueError("items must be a non-empty list.")
        if len(raw_items) > 20:
            raise ValueError("At most 20 stickers may be uploaded per batch_upload call.")

        default_cat = str(p.get("category") or "general")
        default_tags = p.get("tags")
        default_char = str(p.get("character") or "")
        default_dup = _as_bool(p.get("allow_visual_dup"), False)

        results: list[dict[str, Any]] = []
        created_count = 0
        duplicate_count = 0
        failed_count = 0
        for idx, raw in enumerate(raw_items):
            if not isinstance(raw, dict):
                failed_count += 1
                results.append({"index": idx, "ok": False, "error": "invalid_item"})
                continue
            if raw.get("file_path"):
                failed_count += 1
                results.append({"index": idx, "ok": False, "error": "raw_file_path_not_allowed"})
                continue
            try:
                entry, created = await _collect_gallery_sticker(
                    image_bytes=_validate_image_bytes_param(raw.get("image_bytes")),
                    image_base64=str(raw.get("image_base64") or ""),
                    category=str(raw.get("category") or default_cat),
                    description=str(raw.get("description") or ""),
                    overlay_text=str(raw.get("overlay_text") or ""),
                    tags=raw.get("tags") if raw.get("tags") is not None else default_tags,
                    scenes=raw.get("scenes"),
                    emotions=raw.get("emotions"),
                    character=str(raw.get("character") or default_char),
                    **upload_scope(raw, p),
                    allow_visual_dup=_as_bool(raw.get("allow_visual_dup"), default_dup),
                )
                if created:
                    created_count += 1
                else:
                    duplicate_count += 1
                results.append({"index": idx, "ok": True, "created": created, "sticker": entry.to_dict()})
            except Exception as exc:
                failed_count += 1
                message = str(exc)[:200] if isinstance(exc, ValueError) else "上传失败，请重试"
                results.append({"index": idx, "ok": False, "error": message})
        return {
            "status": "ok",
            "uploaded_count": created_count + duplicate_count,
            "created_count": created_count,
            "duplicate_count": duplicate_count,
            "failed_count": failed_count,
            "items": results,
        }

    async def batch_stickers(
        query: dict[str, Any] | None = None,
        body: dict[str, Any] | None = None,
        **kwargs: Any,
    ) -> dict[str, Any]:
        p = _merge_params(query, body, kwargs)
        sticker_ids = p.get("sticker_ids")
        if not isinstance(sticker_ids, list):
            raise ValueError("sticker_ids must be a list.")
        action = str(p.get("action") or "").strip()
        changes = {
            k: p[k]
            for k in ("category", "tags", "add_tags", "scenes", "emotions", "character", "scope_mode", "origin_scope", "is_favorite")
            if k in p
        }
        result = await library.batch_operate(
            sticker_ids,
            action=action,
            changes=changes,
            remove_file=_as_bool(p.get("remove_file"), True),
        )
        return {"status": "ok", **result}

    async def list_duplicates(
        query: dict[str, Any] | None = None,
        body: dict[str, Any] | None = None,
        **kwargs: Any,
    ) -> dict[str, Any]:
        p = _merge_params(query, body, kwargs)
        raw_th = p.get("threshold")
        default_th = library.duplicate_threshold()
        threshold = max(0, min(128, default_th if raw_th is None or raw_th == "" else _as_int(raw_th, default_th)))
        clusters = await asyncio.to_thread(library.duplicate_clusters_detailed, threshold=threshold)
        return {"status": "ok", "threshold": threshold, "count": len(clusters), "clusters": clusters}

    async def merge_duplicates(
        query: dict[str, Any] | None = None,
        body: dict[str, Any] | None = None,
        **kwargs: Any,
    ) -> dict[str, Any]:
        p = _merge_params(query, body, kwargs)
        keeper_id = str(p.get("keeper_id") or "").strip()
        remove_ids = p.get("remove_ids")
        if not keeper_id or not isinstance(remove_ids, list):
            raise ValueError("keeper_id and remove_ids list are required.")
        if _as_bool(p.get("preview"), False):
            plan = await asyncio.to_thread(library.archive.preview, keeper_id, remove_ids, _as_bool(p.get("merge_tags"), True))
            return {"status": "ok", **plan}
        res = await library.merge_duplicates(
            keeper_id,
            remove_ids,
            merge_tags=_as_bool(p.get("merge_tags"), True),
            remove_file=_as_bool(p.get("remove_file"), True),
            preview_token=str(p["preview_token"]) if "preview_token" in p else None,
        )
        return {"status": "ok", **res}

    async def list_pending(query=None, body=None, **kwargs: Any) -> dict[str, Any]:
        p = _merge_params(query, body, kwargs)
        page = await asyncio.to_thread(
            pending_page, library, str(p.get("source") or ""), str(p.get("age") or ""),
            _as_bool(p.get("duplicates")), _as_int(p.get("limit"), 24), _as_int(p.get("offset"), 0),
        )
        return {"status": "ok", **page}

    async def archive_pending(query=None, body=None, **kwargs: Any) -> dict[str, Any]:
        p = _merge_params(query, body, kwargs)
        if _as_bool(p.get("preview")):
            res = await asyncio.to_thread(library.archive.preview, "", p.get("sticker_ids"), False)
        else:
            res = await asyncio.to_thread(
                library.archive.commit, "", p.get("sticker_ids"), False, str(p.get("preview_token") or "")
            )
        return {"status": "ok", **res}

    async def list_archives(query=None, body=None, **kwargs: Any) -> dict[str, Any]:
        p = _merge_params(query, body, kwargs)
        page = await asyncio.to_thread(library.archive.list_archives, _as_int(p.get("limit"), 20), _as_int(p.get("offset"), 0))
        return {"status": "ok", **page}

    async def restore_archive(query=None, body=None, **kwargs: Any) -> dict[str, Any]:
        p = _merge_params(query, body, kwargs)
        return {"status": "ok", **await asyncio.to_thread(library.archive.restore, str(p.get("archive_id") or ""))}

    async def reindex_stickers(
        query: dict[str, Any] | None = None,
        body: dict[str, Any] | None = None,
        **kwargs: Any,
    ) -> dict[str, Any]:
        p = _merge_params(query, body, kwargs)
        res = await library.reindex_embeddings(
            force=_as_bool(p.get("force"), False),
            limit=_as_int(p.get("limit"), 200),
        )
        return {"status": "ok", **res}

    async def split_sheet(
        query: dict[str, Any] | None = None,
        body: dict[str, Any] | None = None,
        **kwargs: Any,
    ) -> dict[str, Any]:
        p = _merge_params(query, body, kwargs)
        if p.get("file_path") or p.get("output_dir"):
            raise ValueError("REST API does not accept raw file_path or output_dir; use image_base64 and save_to_library.")
        raw_rows = _as_int(p.get("rows"), 0)
        raw_cols = _as_int(p.get("cols"), 0)
        rows = max(1, min(12, raw_rows)) if raw_rows > 0 else None
        cols = max(1, min(12, raw_cols)) if raw_cols > 0 else None
        cfg = library._cfg()
        transparent = _as_bool(p.get("transparent"), bool(cfg.get("split_transparent_default", True)))
        save_to_lib = _as_bool(p.get("save_to_library"), False)
        target = upload_scope(p) if save_to_lib else {}
        include_preview = _as_bool(p.get("include_preview_base64"), not save_to_lib)
        raw_tol = p.get("tolerance")
        raw_pad = p.get("padding")
        raw_mg = p.get("max_grid")
        cfg_tol = 24 if cfg.get("split_bg_tolerance") is None else int(cfg["split_bg_tolerance"])
        cfg_pad = 4 if cfg.get("split_padding_px") is None else int(cfg["split_padding_px"])
        cfg_mg = 6 if cfg.get("split_max_grid") is None else int(cfg["split_max_grid"])

        pieces = await asyncio.to_thread(
            splitter.split,
            image_bytes=_validate_image_bytes_param(p.get("image_bytes")),
            image_base64=str(p.get("image_base64") or ""),
            mode=str(p.get("mode") or cfg.get("default_split_mode") or "auto"),
            rows=rows,
            cols=cols,
            transparent=transparent,
            tolerance=max(0, min(100, cfg_tol if raw_tol is None or raw_tol == "" else _as_int(raw_tol, cfg_tol))),
            padding=max(0, min(40, cfg_pad if raw_pad is None or raw_pad == "" else _as_int(raw_pad, cfg_pad))),
            max_grid=max(2, min(12, cfg_mg if raw_mg is None or raw_mg == "" else _as_int(raw_mg, cfg_mg))),
            min_area_ratio=max(0.0005, min(0.05, _as_float(p.get("min_area_ratio"), _as_float(cfg.get("split_min_area_ratio"), 0.004)))),
        )
        items: list[dict[str, Any]] = []
        for piece in pieces:
            if save_to_lib:
                entry, _ = await _collect_gallery_sticker(
                    image_bytes=piece.image_bytes,
                    category=str(p.get("category") or "general"),
                    character=str(p.get("character") or ""),
                    tags=p.get("tags"),
                    **target,
                    allow_visual_dup=True,
                )
                piece.sticker_id = entry.sticker_id
                piece.file_path = entry.file_path
            item = piece.to_dict()
            if include_preview and piece.image_bytes:
                item["preview_base64"] = base64.b64encode(piece.image_bytes).decode("ascii")
            items.append(item)
        return {"status": "ok", "count": len(items), "items": items}

    async def commit_split_pieces(
        query: dict[str, Any] | None = None,
        body: dict[str, Any] | None = None,
        **kwargs: Any,
    ) -> dict[str, Any]:
        p = _merge_params(query, body, kwargs)
        raw_items = p.get("items")
        if not isinstance(raw_items, list) or not raw_items:
            raise ValueError("items must be a non-empty list of selected split pieces.")
        if len(raw_items) > 64:
            raise ValueError("每次最多保存 64 张切片，请分批提交。")
        # Keep the original successful sticker list. Only receipts are positional,
        # including malformed inputs, failed writes and exact duplicates.
        saved: list[dict[str, Any]] = []
        receipts: list[dict[str, Any]] = []
        for idx, raw in enumerate(raw_items):
            if not isinstance(raw, dict):
                receipts.append({"index": idx, "ok": False, "error": "切片格式无效"})
                continue
            b64 = str(raw.get("image_base64") or raw.get("preview_base64") or "").strip()
            if not b64:
                receipts.append({"index": idx, "ok": False, "error": "缺少切片图片"})
                continue
            try:
                entry, created = await _collect_gallery_sticker(
                    image_base64=b64,
                    category=str(raw.get("category") or p.get("category") or "general"),
                    description=str(raw.get("description") or ""),
                    overlay_text=str(raw.get("overlay_text") or ""),
                    tags=raw.get("tags") if raw.get("tags") is not None else p.get("tags"),
                    character=str(raw.get("character") or p.get("character") or ""),
                    **upload_scope(raw, p),
                    allow_visual_dup=True,
                )
            except ValueError as exc:
                receipts.append({"index": idx, "ok": False, "error": str(exc)[:160]})
                continue
            except Exception:
                # Do not expose file paths or database details in a per-piece error.
                receipts.append({"index": idx, "ok": False, "error": "保存失败，请重试"})
                continue
            saved.append(entry.to_dict())
            receipts.append({"index": idx, "ok": True, "created": created, "sticker_id": entry.sticker_id})
        return {
            "status": "ok", "saved_count": len(saved), "failed_count": len(raw_items) - len(saved),
            "items": saved, "receipts": receipts,
        }

    async def get_sticker_preview(
        query: dict[str, Any] | None = None,
        body: dict[str, Any] | None = None,
        **kwargs: Any,
    ) -> dict[str, Any]:
        p = _merge_params(query, body, kwargs)
        sticker_id = str(p.get("sticker_id") or "").strip()
        entry = store.get_sticker(sticker_id)
        if entry is None:
            raise KeyError(f"Sticker not found: {sticker_id}")

        def _read_preview() -> bytes:
            path = Path(entry.file_path).resolve()
            if not path.is_relative_to(library.data_dir.resolve()):
                raise ValueError("Sticker preview path outside plugin data directory.")
            if not path.is_file():
                raise KeyError(f"Sticker file missing: {sticker_id}")
            return path.read_bytes()

        raw = await asyncio.to_thread(_read_preview)
        return {
            "status": "ok",
            "sticker_id": sticker_id,
            "width": entry.width,
            "height": entry.height,
            "mime_type": sniff_image_mime(raw, entry.img_format),
            "data_base64": base64.b64encode(raw).decode("ascii"),
        }

    routes = [
        ("GET", f"{API_PREFIX}/overview", get_overview, "视觉工坊总览统计与分面计数"),
        ("GET", f"{API_PREFIX}/stickers", list_stickers, "按条件分页查询表情包图库"),
        ("POST", f"{API_PREFIX}/stickers", upload_sticker, "上传或收录表情包（自动去重）"),
        ("POST", f"{API_PREFIX}/stickers/search", search_stickers, "词法与语义向量混合检索表情包"),
        ("POST", f"{API_PREFIX}/stickers/update", update_sticker, "更新表情包标签与元数据"),
        ("POST", f"{API_PREFIX}/stickers/delete", delete_sticker, "删除指定表情包"),
        ("POST", f"{API_PREFIX}/stickers/batch_upload", batch_upload_stickers, "批量上传表情包（拖拽/粘贴队列，单次最多 20 张）"),
        ("POST", f"{API_PREFIX}/stickers/batch", batch_stickers, "批量删除或批量修改表情包标签分类"),
        ("GET", f"{API_PREFIX}/stickers/duplicates", list_duplicates, "扫描视觉重复表情包簇"),
        ("POST", f"{API_PREFIX}/stickers/duplicates/merge", merge_duplicates, "预览或合并所选相似表情包"),
        ("GET", f"{API_PREFIX}/stickers/pending", list_pending, "按来源、库龄及相似候选筛选待审图"),
        ("POST", f"{API_PREFIX}/stickers/pending/archive", archive_pending, "预览或隔离待审图"),
        ("GET", f"{API_PREFIX}/stickers/archives", list_archives, "查询图库隔离记录"),
        ("POST", f"{API_PREFIX}/stickers/archives/restore", restore_archive, "恢复图片与角色绑定"),
        ("POST", f"{API_PREFIX}/stickers/reindex", reindex_stickers, "重建表情包语义向量索引"),
        ("POST", f"{API_PREFIX}/stickers/split", split_sheet, "切分表情包合图（自动/网格/轮廓，返回单张预览）"),
        ("POST", f"{API_PREFIX}/stickers/split/commit", commit_split_pieces, "选择性保存切分后的表情包入库"),
        ("GET", f"{API_PREFIX}/stickers/preview", get_sticker_preview, "获取表情包图片 Base64 预览"),
    ]
    for method, path, fn, summary in routes:
        handle.register_api(method, path, fn, summary=summary)

    register_studio_routes(
        handle,
        store=store,
        library=library,
        generation=generation,
        templates=templates,
        limits=limits,
        get_config=get_config,
        update_config=update_config,
    )
