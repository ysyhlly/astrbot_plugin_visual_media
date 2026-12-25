"""Transactional, non-destructive gallery review. Never move or unlink image files."""

from __future__ import annotations

import hashlib
import time
import uuid
from dataclasses import dataclass, replace
from pathlib import Path
from typing import TYPE_CHECKING, Any

from ..defaults import MAX_EMOTIONS, MAX_SCENES, MAX_TAGS
from ..models import CharacterProfile, StickerEntry
from .gallery_scan import eligible
from .sticker_utils import hamming_distance, normalize_labels

if TYPE_CHECKING:
    from .sticker_library import StickerLibraryService


def _ids(values: list[str], keeper: str) -> list[str]:
    if not isinstance(values, list) or any(not isinstance(v, str) or not v.strip() for v in values):
        raise ValueError("请选择有效的图片。")
    selected = list(dict.fromkeys(v.strip() for v in values))
    if not selected or keeper in selected:
        raise ValueError("请逐张勾选副图，主图不能同时移入隔离区。")
    return selected


def _combined(keeper: StickerEntry, items: list[StickerEntry]) -> StickerEntry:
    result = replace(keeper)
    for other in items:
        result.tags = normalize_labels([*result.tags, *other.tags], max_items=MAX_TAGS)
        result.scenes = normalize_labels([*result.scenes, *other.scenes], max_items=MAX_SCENES)
        result.emotions = normalize_labels([*result.emotions, *other.emotions], max_items=MAX_EMOTIONS)
        result.description = result.description or other.description
        result.overlay_text = result.overlay_text or other.overlay_text
        result.character = result.character or other.character
        result.use_count += other.use_count
    return result


def _summary(entry: StickerEntry) -> dict[str, Any]:
    data = entry.to_dict()
    for field in ("sha256", "file_path", "phash"):
        data.pop(field)
    return data


@dataclass
class _Plan:
    keeper: StickerEntry | None
    result: StickerEntry | None
    items: list[StickerEntry]
    changes: list[tuple[CharacterProfile, list[str]]]
    preview: dict[str, Any]


class GalleryArchive:
    def __init__(self, library: StickerLibraryService) -> None:
        self.library = library
        self.store = library.store

    def _check_file(self, entry: StickerEntry) -> bool:
        try:
            path = Path(entry.file_path)
            return (bool(entry.file_path) and not path.is_symlink() and path.is_file()
                    and path.resolve().is_relative_to(self.library.stickers_dir.resolve()))
        except (ValueError, OSError, RuntimeError):
            return False

    def _plan(self, keeper_id: str, ids: list[str], merge_tags: bool) -> _Plan:
        selected = _ids(ids, keeper_id)
        entries = []
        for sid in ([keeper_id] if keeper_id else []) + selected:
            entry = self.store.get_sticker(sid)
            if not entry:
                raise ValueError("所选图片已不存在，请刷新后重新选择。")
            entries.append(entry)
        keeper = entries[0] if keeper_id else None
        items = entries[1:] if keeper else entries
        threshold = self.library.duplicate_threshold()
        blockers: list[str] = []
        if keeper:
            if not eligible(keeper.scope_mode, keeper.origin_scope):
                blockers.append("角色专用、私有或来源不明的群图不参与合并。")
            if len({e.character for e in entries if e.character}) > 1:
                blockers.append("图片的关联角色不同，请先核对角色归属。")
            for item in items:
                if (item.scope_mode, item.origin_scope) != (keeper.scope_mode, keeper.origin_scope):
                    blockers.append("主图与副图的可见范围和来源群必须完全一致。")
                if hamming_distance(item.phash, keeper.phash) > threshold:
                    blockers.append(f"{item.sticker_id} 与主图不在当前相似阈值内。")
        elif any(item.scope_mode != "pending" for item in items):
            blockers.append("归档仅接受人工待审池的图片。")
        for item in entries:
            if not self._check_file(item):
                blockers.append(f"{item.sticker_id} 原图缺失或位置异常。")
            if item is not keeper and item.is_favorite:
                blockers.append(f"{item.sticker_id} 已收藏，请保留该图。")

        # Character lookup permits both sticker IDs and SHA-256 aliases. Match
        # that precedence and keep the first position if two views collapse.
        aliases = {e.sha256: e.sticker_id for e in entries}
        aliases.update({e.sticker_id: e.sticker_id for e in entries})
        by_image: dict[str, list[dict[str, Any]]] = {e.sticker_id: [] for e in entries}
        changes = []
        owners = []
        for profile in self.store.list_characters():
            if not any(r in aliases for r in profile.references):
                continue
            owners.append((profile.key, profile.references, profile.isolate_references, profile.updated_at))
            if profile.isolate_references:
                blockers.append(f"角色「{profile.name}」要求隔离参考，不能合并或归档。")
            if not keeper or keeper.scope_mode != "public":
                blockers.append(f"角色「{profile.name}」的参考图不能迁移至此范围。")
            after = []
            assigned = False
            for ref in profile.references:
                sid = aliases.get(ref)
                if not sid:
                    after.append(ref)
                    continue
                by_image[sid].append({"key": profile.key, "name": profile.name, "isolated": profile.isolate_references})
                if not assigned:
                    after.append(ref if sid == keeper_id else keeper_id)
                    assigned = True
            if after != profile.references:
                changes.append((profile, after))

        result = _combined(keeper, items) if keeper and merge_tags else keeper
        state = [keeper_id, merge_tags, threshold, [e.to_dict() for e in entries], owners]
        token = hashlib.sha256(self.store.dumps_json(state).encode()).hexdigest()
        preview = {
            "preview_token": token, "allowed": not blockers, "blockers": list(dict.fromkeys(blockers)),
            "keeper_id": keeper_id, "remove_ids": selected, "threshold": threshold,
            "members": [{**_summary(e), "references": by_image[e.sticker_id]} for e in entries],
            "migrations": [p.key for p, _ in changes], "result": _summary(result) if result else None,
        }
        return _Plan(keeper, result, items, changes, preview)

    def preview(self, keeper_id: str, ids: list[str], merge_tags: bool = True) -> dict[str, Any]:
        with self.store.pending_transaction() as db:
            if not db.in_transaction:
                db.execute("BEGIN")
            return self._plan(keeper_id, ids, merge_tags).preview

    def commit(self, keeper_id: str, ids: list[str], merge_tags: bool = True,
               preview_token: str | None = None) -> dict[str, Any]:
        with self.store.pending_transaction() as db:
            if not db.in_transaction:
                db.execute("BEGIN IMMEDIATE")
            plan = self._plan(keeper_id, ids, merge_tags)
            if not plan.preview["allowed"]:
                raise ValueError(" ".join(plan.preview["blockers"]))
            # Old merge clients supplied the explicit ID list only. New clients
            # and pending archives bind confirmation to the exact reviewed state.
            if (not keeper_id or preview_token is not None) and preview_token != plan.preview["preview_token"]:
                raise ValueError("预览已失效，请重新核对图片及角色引用。")
            aid = uuid.uuid4().hex
            now = time.time()
            snapshot = {
                "before": plan.keeper.to_dict() if plan.keeper else None,
                "after": plan.result.to_dict() if plan.result else None,
                "items": [item.to_dict() for item in plan.items],
                "profiles": [{"key": p.key, "before": p.references, "after": after} for p, after in plan.changes],
                "vectors": [r for item in plan.items if (r := self.store.fetchone(
                    "SELECT * FROM sticker_embeddings WHERE sticker_id=?", (item.sticker_id,)))],
            }
            db.execute("INSERT INTO gallery_archives VALUES (?,?,?,?)",
                       (aid, now, keeper_id, self.store.dumps_json(snapshot)))
            for profile, after in plan.changes:
                self.store.upsert_character(replace(profile, references=after, updated_at=now))
            if plan.result and merge_tags:
                plan.result.updated_at = now
                self.store.upsert_sticker(plan.result)
            for item in plan.items:
                db.execute("INSERT INTO gallery_reserved VALUES (?,?,?,?,?,?)",
                           (item.sticker_id, aid, item.sha256, item.phash, item.scope_mode, item.byte_size))
                if not self.store.delete_sticker(item.sticker_id):
                    raise ValueError("图片已变化，已取消整批操作。")
        self.library.pending.invalidate()
        return {
            "archive_id": aid, "keeper": plan.result.to_dict() if plan.result else None,
            "removed_ids": plan.preview["remove_ids"], "removed_count": len(plan.items),
            "migrations": plan.preview["migrations"],
        }

    def list_archives(self, limit: int, offset: int) -> dict[str, Any]:
        page = self.store.paginate("gallery_archives", order_by="created_at DESC", limit=limit, offset=offset)
        for row in page["items"]:
            snap = self.store.loads_json(row.pop("snapshot"), {})
            row["members"] = [_summary(StickerEntry(**s)) for s in snap["items"]]
            row["migrations"] = [p["key"] for p in snap["profiles"]]
        return page

    def restore(self, archive_id: str) -> dict[str, Any]:
        with self.store.pending_transaction() as db:
            if not db.in_transaction:
                db.execute("BEGIN IMMEDIATE")
            row = self.store.fetchone("SELECT * FROM gallery_archives WHERE archive_id=?", (archive_id,))
            if not row:
                raise ValueError("隔离记录不存在或已经恢复。")
            snap = self.store.loads_json(row["snapshot"], {})
            items = [StickerEntry(**s) for s in snap["items"]]
            for item in items:
                if not self._check_file(item):
                    raise ValueError("隔离原图缺失或路径异常，已保留隔离记录。")
                if self.store.get_sticker(item.sticker_id) or self.store.get_sticker_by_sha256(item.sha256):
                    raise ValueError("图片标识已被占用，无法覆盖。")
            if row["keeper_id"]:
                keeper = self.store.get_sticker(row["keeper_id"])
                if not keeper or keeper.sha256 != snap["before"]["sha256"]:
                    raise ValueError("主图缺失或已被替换，请先恢复主图。")
                # Preserve subsequent edits and new usage. Never rewrite visibility.
                for key, before in snap["before"].items():
                    after = snap["after"][key]
                    if before == after:
                        continue
                    if key == "use_count":
                        keeper.use_count = max(0, keeper.use_count - (after - before))
                    elif getattr(keeper, key) == after:
                        setattr(keeper, key, before)
                keeper.updated_at = time.time()
                self.store.upsert_sticker(keeper)
            for change in snap["profiles"]:
                profile = self.store.get_character(change["key"])
                if not profile or profile.isolate_references or profile.references != change["after"]:
                    raise ValueError("角色绑定已变化，请先核对角色或按倒序恢复，未覆盖后续修改。")
                self.store.upsert_character(replace(profile, references=change["before"], updated_at=time.time()))
            db.execute("DELETE FROM gallery_archives WHERE archive_id=?", (archive_id,))
            for item in items:
                self.store.upsert_sticker(item)
            for vector in snap["vectors"]:
                db.execute("INSERT INTO sticker_embeddings VALUES (:sticker_id,:vector_json,:dim,:model_sig,:updated_at)", vector)
        self.library.pending.invalidate()
        return {"archive_id": archive_id, "restored_ids": [s.sticker_id for s in items], "restored_count": len(items)}
