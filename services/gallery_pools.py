"""Read-only inventory and admission diagnostics for the two intake paths."""

from __future__ import annotations

import sqlite3
import time
from collections import Counter
from typing import TYPE_CHECKING, Any

from ..models import StickerEntry
from .gallery_scan import eligible
from .persona_review import supports

if TYPE_CHECKING:
    from .sticker_library import StickerLibraryService

MB = 1024**2


def _limits(cfg: dict[str, Any]) -> tuple[int, int]:
    return int(cfg.get("max_reg_num", 100)), int(cfg.get("max_disk_mb", 256)) * MB


def check_insert_capacity(db: sqlite3.Connection, entry: StickerEntry, cfg: dict[str, Any], *, previous: str = "") -> None:
    """Reject overflow at the writer instead of evicting unrelated originals."""
    if entry.scope_mode == previous:
        return
    if entry.scope_mode == "pending":
        from .pending_pool import PendingLimitReached, PendingPool
        limits = (int(cfg.get("steal_pool_capacity", 200)), int(cfg.get("max_pending_disk_mb", 128)) * MB)
        if not PendingPool._fits(db, limits, entry.byte_size):
            raise PendingLimitReached("待审核池的数量或登记容量已满，请先处理待审图片。")
        return
    if entry.scope_mode not in {"group", "public"}:
        return
    count_limit, size_limit = _limits(cfg)
    groups, size = db.execute(
        "SELECT count(*) FILTER (WHERE scope_mode='group'),coalesce(sum(max(byte_size,0)),0) "
        "FROM stickers WHERE scope_mode IN ('group','public')"
    ).fetchone()
    if previous not in {"group", "public"} and size_limit > 0 and size + entry.byte_size > size_limit:
        raise ValueError("正式库剩余登记容量不足，未删除已有图片。")
    if entry.scope_mode == "group" and count_limit > 0 and groups >= count_limit:
        raise ValueError("群聊限定图片数量已达上限，未删除已有图片。")


def _pool(count: int, size: int, limits: tuple[int, int]) -> dict[str, Any]:
    count_limit, size_limit = limits
    reasons = []
    if count >= count_limit:
        reasons.append("数量已达上限")
    if size >= size_limit:
        reasons.append("登记容量已满")
    return {
        "count": count, "bytes": size, "limit_count": count_limit, "limit_bytes": size_limit,
        "remaining_count": max(0, count_limit - count), "remaining_bytes": max(0, size_limit - size),
        "blocked_reasons": reasons,
    }


def _age(created: float, now: float) -> str:
    days = (now - created) / 86400
    return "week" if days < 7 else "month" if days < 30 else "older"


def _source(raw: str) -> str:
    if not raw:
        return "未登记来源"
    return raw if eligible("group", raw) else "私有或无法识别"


def _pending_rows(db: sqlite3.Connection):
    return db.execute(
        "SELECT sticker_id,origin_scope,created_at FROM stickers WHERE scope_mode='pending' ORDER BY created_at,sticker_id"
    )


def inventory(library: StickerLibraryService) -> dict[str, Any]:
    cfg, now = library._cfg(), time.time()
    with library.store.pending_transaction() as db:
        if not db.in_transaction:
            db.execute("BEGIN")
        status, candidates = library.scan.status(library.duplicate_threshold())
        modes = {mode: (count, size) for mode, count, size in db.execute(
            "SELECT scope_mode,count(*),sum(max(byte_size,0)) FROM stickers GROUP BY scope_mode"
        )}
        public, group = modes.get("public", (0, 0)), modes.get("group", (0, 0))
        official = _pool(public[0] + group[0], public[1] + group[1], _limits(cfg))
        pending = _pool(*modes.get("pending", (0, 0)), library.pending.limits())
        sources, ages, matching = Counter(), Counter(), 0
        for sid, origin, created in _pending_rows(db):
            sources[_source(origin)] += 1
            ages[_age(created, now)] += 1
            matching += int(candidates is not None and sid in candidates)
        pending.update(sources=dict(sources), ages=dict(ages), candidates=matching if candidates is not None else None)
        reserved = db.execute("SELECT count(*),coalesce(sum(byte_size),0) FROM gallery_reserved").fetchone()
        override = db.execute("SELECT 1 FROM media_preferences WHERE auto_collect=1 LIMIT 1").fetchone()
    persona = cfg.get("sticker_intake") == "persona_qq"
    review = not persona and cfg.get("audit_required") is not False
    active = "persona_qq" if persona else "legacy_pending" if review else "legacy_group"
    reasons = []
    if not cfg.get("auto_collect_stickers", False) and (persona or not override):
        reasons.append("自动收图未开启")
    if persona:
        if not cfg.get("sticker_intake_personas"):
            reasons.append("未指定精选人设")
        if not supports(cfg.get("vision_provider_id"), "vision"):
            reasons.append("未配置可用的本地识图模型")
        reasons.extend(official["blocked_reasons"])
    elif review:
        reasons.extend(pending["blocked_reasons"])
    else:
        if group[0] >= official["limit_count"] > 0:
            reasons.append("群聊限定图片数量已达上限")
        if official["bytes"] >= official["limit_bytes"] > 0:
            reasons.append("正式库登记容量已满")
    return {
        "duplicate_clusters": status["count"], "duplicate_scan": status,
        "pools": {
            "mode": active, "blocked_reasons": reasons, "auto_collect": bool(cfg.get("auto_collect_stickers")),
            "policy_only": bool(not persona and not cfg.get("auto_collect_stickers") and override),
            "official": {**official, "group_count": group[0]}, "pending": pending,
            "reference_count": modes.get("reference", (0, 0))[0],
            "archived": {"count": reserved[0], "bytes": reserved[1]},
        },
    }


def pending_page(library: StickerLibraryService, source: str, age: str, duplicates: bool,
                 limit: int, offset: int) -> dict[str, Any]:
    """Oldest first, with the same buckets as inventory. No image data or sender IDs."""
    now, limit, offset = time.time(), max(1, min(limit, 50)), max(0, offset)
    with library.store.pending_transaction() as db:
        if not db.in_transaction:
            db.execute("BEGIN")
        _, candidates = library.scan.status(library.duplicate_threshold())
        if duplicates and candidates is None:
            raise ValueError("请先刷新相似图扫描。")
        ids = [sid for sid, origin, created in _pending_rows(db)
               if (not source or source == _source(origin)) and (not age or age == _age(created, now))
               and (not duplicates or sid in candidates)]
        items = []
        for sid in ids[offset:offset + limit]:
            item = library.store.get_sticker(sid)
            items.append({
                "sticker_id": sid, "origin_scope": _source(item.origin_scope), "created_at": item.created_at,
                "description": item.description, "tags": item.tags, "is_favorite": item.is_favorite,
                "byte_size": item.byte_size, "candidate": sid in candidates if candidates is not None else None,
            })
    return {"items": items, "total": len(ids), "limit": limit, "offset": offset}
