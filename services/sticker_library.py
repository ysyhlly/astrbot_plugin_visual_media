"""Sticker / meme library: collection, hash/pHash dedup, hybrid search, and media policies."""

from __future__ import annotations

import asyncio
import base64
import hashlib
import time
import uuid
from pathlib import Path
from typing import Any

from chat_dynamics.sdk import LLMGateway

from ..defaults import (
    DEFAULT_COOLDOWN_SECONDS,
    MAX_DESC_CHARS,
    MAX_EMOTIONS,
    MAX_IMAGE_BYTES,
    MAX_OVERLAY_CHARS,
    MAX_SCENES,
    MAX_TAGS,
    PHASH_HAMMING_THRESHOLD,
    VALID_FREQUENCIES,
    VALID_SCOPE_MODES,
    scopes_match,
)
from ..models import MediaPreference, StickerEntry, StickerSearchResult
from ..store import VisualStore
from ..store.gallery import ensure_gallery
from .gallery_archive import GalleryArchive
from .gallery_pools import check_insert_capacity
from .gallery_scan import GalleryScan
from .gallery_scope import edit_scope
from .pending_pool import PendingPool
from .sticker_index import StickerIndexSnapshot, StickerSearchIndex, collect_recent_receipts
from .sticker_utils import (
    build_search_document,
    hamming_distance,
    inspect_image_bytes,
    normalize_labels,
)


class StickerLibraryService:
    """Manages sticker ingestion, deduplication, metadata, hybrid search, and policies."""

    def __init__(
        self,
        store: VisualStore,
        data_dir: str | Path,
        *,
        llm: LLMGateway | None = None,
        default_frequency: str = "auto",
        enable_embeddings: bool = True,
        embedding_provider_id: str = "",
        allowed_dirs: list[str | Path] | None = None,
        config_getter: Any = None,
    ) -> None:
        self.store = store
        self.data_dir = Path(data_dir)
        self.stickers_dir = self.data_dir / "stickers"
        self.stickers_dir.mkdir(parents=True, exist_ok=True)
        self.allowed_dirs: list[Path] = [self.data_dir.resolve()]
        for d in allowed_dirs or []:
            self.allowed_dirs.append(Path(d).resolve())
        self.llm = llm
        self.default_frequency = default_frequency if default_frequency in VALID_FREQUENCIES else "auto"
        self.enable_embeddings = enable_embeddings
        self.embedding_provider_id = str(embedding_provider_id or "").strip()
        self._config_getter = config_getter
        ensure_gallery(store)
        self.scan = GalleryScan(store)
        self.archive = GalleryArchive(self)
        self.index = StickerSearchIndex(store)
        self.pending = PendingPool(store, self._cfg)

    def _cfg(self) -> dict[str, Any]:
        val = self._config_getter() if callable(self._config_getter) else None
        return val if isinstance(val, dict) else {}

    def _validate_local_path(self, file_path: str | Path) -> Path:
        resolved = Path(file_path).resolve()
        if not any(resolved.is_relative_to(root) for root in self.allowed_dirs):
            raise PermissionError(f"Access denied outside allowed directories: {file_path}")
        if not resolved.is_file():
            raise FileNotFoundError(f"Sticker source file not found: {resolved}")
        return resolved

    def _decode_input(
        self,
        *,
        image_bytes: bytes | None = None,
        image_base64: str = "",
        file_path: str | Path | None = None,
    ) -> tuple[bytes, str]:
        if image_bytes is not None:
            if not isinstance(image_bytes, (bytes, bytearray, memoryview)):
                raise ValueError("image_bytes must be raw bytes.")
            data = bytes(image_bytes)
            ext = ""
        elif image_base64:
            raw = image_base64.strip()
            if "," in raw and raw.lower().startswith("data:"):
                raw = raw.split(",", 1)[1]
            data = base64.b64decode(raw, validate=False)
            ext = ""
        elif file_path:
            path = self._validate_local_path(file_path)
            data = path.read_bytes()
            ext = path.suffix.lstrip(".").lower()
        else:
            raise ValueError("Provide image_bytes, image_base64, or file_path.")
        if not data:
            raise ValueError("Empty sticker image data.")
        max_mb = max(1, min(64, int(self._cfg().get("upload_max_mb", 20) or 20)))
        max_bytes = max(MAX_IMAGE_BYTES if max_mb >= 20 else 0, max_mb * 1024 * 1024)
        if len(data) > max_bytes:
            raise ValueError(f"图片体积超过上限（{max_mb} MB）。")
        return data, ext

    async def collect_sticker(
        self,
        *,
        image_bytes: bytes | None = None,
        image_base64: str = "",
        file_path: str | Path | None = None,
        category: str = "general",
        description: str = "",
        overlay_text: str = "",
        tags: Any = None,
        scenes: Any = None,
        emotions: Any = None,
        character: str = "",
        scope_mode: str | None = None,
        origin_scope: str = "",
        allow_visual_dup: bool = False,
        phash_threshold: int | None = None,
        automatic_pending: bool = False,
        promote_pending: bool = True,
    ) -> tuple[StickerEntry, bool]:
        """Ingest a sticker with SHA-256 and pHash deduplication.

        Omitting the scope defaults new stickers to public without approving duplicates.
        Only an explicit public upload can promote an exact pending match. Callers
        with a preselected public target can opt out and require separate review.
        Returns ``(entry, created)`` where ``created=False`` indicates an existing duplicate.
        """
        if automatic_pending and scope_mode != "pending":
            raise ValueError("Automatic review cannot change visibility.")
        data, ext_hint = await asyncio.to_thread(
            self._decode_input,
            image_bytes=image_bytes,
            image_base64=image_base64,
            file_path=file_path,
        )
        scope = "public" if scope_mode is None else scope_mode
        if scope not in VALID_SCOPE_MODES:
            raise ValueError("无效的表情可见范围。")
        publish = promote_pending and scope_mode == "public"
        sha256 = hashlib.sha256(data).hexdigest()
        existing = None if automatic_pending else self.store.get_sticker_by_sha256(sha256)
        if existing is not None:
            return await self._exact_duplicate(existing, publish)

        width, height, fmt, phash = await asyncio.to_thread(inspect_image_bytes, data)
        eff_threshold = (
            int(self._cfg().get("phash_hamming_threshold", PHASH_HAMMING_THRESHOLD))
            if phash_threshold is None
            else int(phash_threshold)
        )
        if phash and not allow_visual_dup and not automatic_pending:
            for item in self.store.all_stickers():
                if not item.phash or hamming_distance(phash, item.phash) > eff_threshold:
                    continue
                if scope == "public" and item.scope_mode != "public":
                    continue
                if scope == "group" and item.scope_mode != "public" and not (
                    item.scope_mode == "group" and (not item.origin_scope or not origin_scope or scopes_match(item.origin_scope, origin_scope))
                ):
                    continue
                if scope in {"reference", "pending"} and item.scope_mode != scope:
                    continue
                return item, False

        ext = ext_hint or fmt or "png"
        if ext in {"jpeg", "mpo"}:
            ext = "jpg"
        sticker_id = f"stk_{uuid.uuid4().hex[:12]}"
        dest = self.stickers_dir / f"{sticker_id}.{ext}"

        now = time.time()
        entry = StickerEntry(
            sticker_id=sticker_id, sha256=sha256, file_path=str(dest),
            category=(str(category or "general").strip() or "general")[:32],
            description=str(description or "").strip()[:MAX_DESC_CHARS],
            overlay_text=str(overlay_text or "").strip()[:MAX_OVERLAY_CHARS],
            tags=normalize_labels(tags, max_items=MAX_TAGS),
            scenes=normalize_labels(scenes, max_items=MAX_SCENES),
            emotions=normalize_labels(emotions, max_items=MAX_EMOTIONS),
            character=str(character or "").strip()[:64], scope_mode=scope,
            origin_scope=str(origin_scope or "").strip()[:128], phash=phash,
            width=width, height=height, img_format=fmt or ext, byte_size=len(data),
            created_at=now, updated_at=now,
        )
        if automatic_pending:
            return await self.pending.add(entry, data, None if allow_visual_dup else eff_threshold)
        duplicate = await asyncio.to_thread(self._insert_sticker, entry, data)
        if duplicate is not None:
            return await self._exact_duplicate(duplicate, publish)
        await self.refresh_embedding(entry)
        return entry, True

    async def _exact_duplicate(self, entry: StickerEntry, publish: bool) -> tuple[StickerEntry, bool]:
        if publish and entry.scope_mode == "pending" and not entry.sticker_id.startswith("pick_"):
            entry, promoted = await asyncio.to_thread(self._publish_pending, entry)
            if promoted:
                self.pending.invalidate()
                await self.refresh_embedding(entry)
        return entry, False

    def _publish_pending(self, expected: StickerEntry) -> tuple[StickerEntry, bool]:
        """Recheck identity, visibility and capacity under the same SQLite writer."""
        with self.store.pending_transaction() as db:
            if not db.in_transaction:
                db.execute("BEGIN IMMEDIATE")
            current = self.store.get_sticker_by_sha256(expected.sha256)
            if current is None or current.sticker_id != expected.sticker_id:
                raise ValueError("待审图片已变更，请刷新后重试。")
            if current.scope_mode != "pending":
                return current, False
            current.scope_mode, current.origin_scope = "public", ""
            check_insert_capacity(db, current, self._cfg())
            current.updated_at = time.time()
            self.store.upsert_sticker(current)
            return current, True

    def _insert_sticker(self, entry: StickerEntry, data: bytes) -> StickerEntry | None:
        """A retry can overlap the first request after both passed the fast SHA check."""
        path = Path(entry.file_path)
        owned = committed = False
        try:
            with path.open("xb") as stream:
                owned = True
                stream.write(data)
            with self.store.pending_transaction() as db:
                if not db.in_transaction:
                    db.execute("BEGIN IMMEDIATE")
                if duplicate := self.store.get_sticker_by_sha256(entry.sha256):
                    return duplicate
                if db.execute("SELECT 1 FROM gallery_reserved WHERE sha256=?", (entry.sha256,)).fetchone():
                    raise ValueError("此图已隔离，请从隔离区恢复。")
                if entry.scope_mode in {"group", "public"}:
                    check_insert_capacity(db, entry, self._cfg())
                self.store.upsert_sticker(entry)
            committed = True
            return None
        finally:
            if owned and not committed:
                path.unlink(missing_ok=True)

    async def refresh_embedding(self, entry: StickerEntry) -> bool:
        if (entry.scope_mode == "pending" or entry.sticker_id.startswith("pick_")
                or not self.enable_embeddings or self.llm is None):
            return False
        doc = build_search_document(entry, for_bm25=False)
        if not doc:
            return False
        try:
            vectors = await self.llm.embed([doc], provider_id=self.embedding_provider_id)
        except Exception:
            return False
        if vectors and isinstance(vectors[0], list) and vectors[0]:
            self.store.save_embedding(entry.sticker_id, [float(v) for v in vectors[0]])
            return True
        return False

    async def update_sticker(self, sticker_id: str, changes: dict[str, Any], *, gallery: bool = False) -> StickerEntry:
        with self.store.pending_transaction() as db:
            if not db.in_transaction:
                db.execute("BEGIN IMMEDIATE")
            entry = self.store.get_sticker(sticker_id)
            if entry is None:
                raise KeyError(f"Sticker not found: {sticker_id}")
            self._edit_sticker(db, entry, changes, gallery)
        await self.refresh_embedding(entry)
        return entry

    def _edit_sticker(self, db, entry, changes, gallery):
        previous = entry.scope_mode
        entry.scope_mode, entry.origin_scope = edit_scope(entry, changes, gallery=gallery)
        check_insert_capacity(db, entry, self._cfg(), previous=previous)
        if "category" in changes and changes["category"]:
            entry.category = str(changes["category"]).strip()[:32]
        if "description" in changes:
            entry.description = str(changes["description"] or "").strip()[:MAX_DESC_CHARS]
        if "overlay_text" in changes:
            entry.overlay_text = str(changes["overlay_text"] or "").strip()[:MAX_OVERLAY_CHARS]
        if "tags" in changes:
            entry.tags = normalize_labels(changes["tags"], max_items=MAX_TAGS)
        if "scenes" in changes:
            entry.scenes = normalize_labels(changes["scenes"], max_items=MAX_SCENES)
        if "emotions" in changes:
            entry.emotions = normalize_labels(changes["emotions"], max_items=MAX_EMOTIONS)
        if "character" in changes:
            entry.character = str(changes["character"] or "").strip()[:64]
        if "is_favorite" in changes:
            entry.is_favorite = bool(changes["is_favorite"])
        entry.updated_at = time.time()
        self.store.upsert_sticker(entry)
        if "scope_mode" in changes:
            self.pending.invalidate()

    def delete_sticker(self, sticker_id: str, *, remove_file: bool = False) -> bool:
        entry = self.store.get_sticker(sticker_id)
        if entry is None:
            return False
        deleted = self.store.delete_sticker(sticker_id)
        if deleted:
            self.pending.invalidate()
            self.store.remove_sticker_from_characters(sticker_id)
        if deleted and remove_file and entry.file_path:
            path = Path(entry.file_path)
            if path.is_file() and path.resolve().is_relative_to(self.stickers_dir.resolve()):
                path.unlink(missing_ok=True)
        return deleted

    async def search_stickers(
        self,
        query: str,
        *,
        character: str = "",
        scope_modes: tuple[str, ...] = ("public", "group"),
        scope_key: str = "",
        persona_id: str = "",
        limit: int = 8,
        use_embeddings: bool = True,
    ) -> list[StickerSearchResult]:
        """Hybrid tag/BM25 + optional semantic embedding search with repetition cooldown."""
        hits, _ = await self.search_stickers_page(
            query, character=character, scope_modes=scope_modes, scope_key=scope_key, persona_id=persona_id,
            limit=limit, use_embeddings=use_embeddings,
        )
        return hits

    async def search_stickers_page(
        self,
        query: str,
        *,
        character: str = "",
        scope_modes: tuple[str, ...] = ("public", "group"),
        scope_key: str = "",
        persona_id: str = "",
        limit: int = 8,
        use_embeddings: bool = True,
        category: str = "",
        favorite_only: bool = False,
        offset: int = 0,
    ) -> tuple[list[StickerSearchResult], int]:
        """Return a bounded page and total from the same scoped, ranked snapshot."""
        origin_scope = scope_key if ("group" in scope_modes and scope_key) else (None if "group" not in scope_modes else "")
        q_clean = str(query or "").strip()
        cfg = self._cfg()
        want_embed = bool(use_embeddings and self.enable_embeddings and q_clean and self.llm is not None)

        def _score(snap: StickerIndexSnapshot, vector: list[float] | None) -> tuple[list[StickerSearchResult], int]:
            if not snap.entries:
                return [], 0
            recent_ids, recent_phashes = collect_recent_receipts(
                self.store, self.get_policy, scope_key=scope_key, persona_id=persona_id, cfg=cfg
            )
            hits = self.index.score_snapshot(
                snap, query=q_clean, query_vec=vector, cfg=cfg,
                recent_ids=recent_ids, recent_phashes=recent_phashes, limit=None,
                category=category, favorite_only=favorite_only,
            )
            start = max(0, int(offset))
            return hits[start : start + max(1, min(int(limit), 50))], len(hits)

        if not want_embed:
            def _run_lexical() -> tuple[list[StickerSearchResult], int]:
                snap = self.index.get_snapshot(scope_modes=scope_modes, character=character, origin_scope=origin_scope)
                return _score(snap, None)

            return await asyncio.to_thread(_run_lexical)

        snap = self.index.peek_snapshot(scope_modes=scope_modes, character=character, origin_scope=origin_scope)
        if snap is None:
            snap = await asyncio.to_thread(
                self.index.get_snapshot, scope_modes=scope_modes, character=character, origin_scope=origin_scope
            )
        if not snap.entries:
            return [], 0

        query_vec: list[float] | None = None
        if snap.has_embeddings and self.llm is not None:
            try:
                vecs = await self.llm.embed([q_clean], provider_id=self.embedding_provider_id)
                if vecs and isinstance(vecs[0], list) and vecs[0]:
                    query_vec = [float(v) for v in vecs[0]]
            except Exception:
                query_vec = None

        return await asyncio.to_thread(_score, snap, query_vec)

    def duplicate_threshold(self) -> int:
        try:
            return max(0, min(128, int(self._cfg().get("phash_hamming_threshold", PHASH_HAMMING_THRESHOLD))))
        except (ValueError, TypeError):
            return PHASH_HAMMING_THRESHOLD

    def find_duplicate_clusters(self, *, threshold: int = PHASH_HAMMING_THRESHOLD) -> list[list[str]]:
        return [list(group) for group in self.scan.run(threshold).groups]

    def duplicate_clusters_detailed(self, *, threshold: int = PHASH_HAMMING_THRESHOLD) -> list[dict[str, Any]]:
        # Project fresh metadata (favorites and usage do not invalidate similarity).
        for _ in range(3):
            result = self.scan.run(threshold)
            with self.store.pending_transaction() as db:
                if not db.in_transaction:
                    db.execute("BEGIN")
                if db.execute("SELECT revision FROM gallery_version").fetchone()[0] != result.revision:
                    continue
                ids = [sid for group in result.groups for sid in group]
                entries = {}
                for start in range(0, len(ids), 500):
                    chunk = ids[start:start + 500]
                    rows = db.execute(f"SELECT * FROM stickers WHERE sticker_id IN ({','.join('?' for _ in chunk)})", chunk)
                    entries.update((r["sticker_id"], self.store._row_to_sticker(r)) for r in rows)
                break
        else:
            raise ValueError("图库正在变化，请稍后重试。")
        out = []
        for group in result.groups:
            members = [entries[sid] for sid in group]
            members.sort(key=lambda m: (int(m.is_favorite), m.use_count, m.width * m.height, -m.created_at), reverse=True)
            out.append({"keeper_id": members[0].sticker_id,
                        "members": [{**m.to_dict(), "file_size": m.byte_size} for m in members]})
        return out

    async def merge_duplicates(
        self, keeper_id: str, remove_ids: list[str], *, merge_tags: bool = True, remove_file: bool = True,
        preview_token: str | None = None,
    ) -> dict[str, Any]:
        """Legacy remove_file is accepted but never unlinks an original."""
        if not keeper_id or not keeper_id.strip():
            raise ValueError("请选择主图。")
        return await asyncio.to_thread(self.archive.commit, keeper_id, remove_ids, merge_tags, preview_token)

    async def batch_operate(
        self,
        sticker_ids: list[str],
        *,
        action: str,
        changes: dict[str, Any] | None = None,
        remove_file: bool = True,
    ) -> dict[str, Any]:
        """Batch delete or batch update metadata across selected stickers."""
        ids = list(dict.fromkeys(str(x).strip() for x in sticker_ids if str(x or "").strip()))
        if not ids:
            raise ValueError("sticker_ids must be a non-empty list.")
        affected: list[str] = []
        if action == "delete":
            for sid in ids:
                if self.delete_sticker(sid, remove_file=remove_file):
                    affected.append(sid)
            return {"action": "delete", "affected": len(affected), "sticker_ids": affected}
        if action == "update":
            patch = dict(changes or {})
            add_tags = normalize_labels(patch.pop("add_tags", None), max_items=MAX_TAGS)
            updated = []
            with self.store.pending_transaction() as db:
                if not db.in_transaction:
                    db.execute("BEGIN IMMEDIATE")
                for sid in ids:
                    entry = self.store.get_sticker(sid)
                    if entry is None:
                        continue
                    item_patch = dict(patch)
                    if add_tags and "tags" not in item_patch:
                        item_patch["tags"] = normalize_labels([*entry.tags, *add_tags], max_items=MAX_TAGS)
                    self._edit_sticker(db, entry, item_patch, True)
                    updated.append(entry)
                    affected.append(sid)
            for entry in updated:
                await self.refresh_embedding(entry)
            return {"action": "update", "affected": len(affected), "sticker_ids": affected}
        raise ValueError(f"Unsupported batch action: {action}")

    async def reindex_embeddings(self, *, force: bool = False, limit: int = 200) -> dict[str, Any]:
        """Compute or refresh semantic embeddings for stickers in the library."""
        entries = self.store.all_stickers(scope_modes=("public", "group", "reference"))
        existing = set() if force else {
            row["sticker_id"] for row in self.store.fetchall(
                "SELECT e.sticker_id FROM sticker_embeddings e JOIN stickers s USING(sticker_id) "
                "WHERE s.scope_mode != 'pending'"
            )
        }
        targets = [e for e in entries if e.sticker_id not in existing and not e.sticker_id.startswith("pick_")][: max(1, min(int(limit), 1000))]
        indexed = 0
        failed = 0
        for entry in targets:
            ok = await self.refresh_embedding(entry)
            if ok:
                indexed += 1
            else:
                failed += 1
        return {
            "total": len(entries),
            "targeted": len(targets),
            "indexed": indexed,
            "failed": failed,
            "embeddings_enabled": self.enable_embeddings,
        }

    # ── Preference Policies ───────────────────────────────────────────────

    def get_policy(self, scope_key: str, persona_id: str = "") -> MediaPreference:
        pref = self.store.get_preference(scope_key, persona_id)
        if pref is not None:
            return pref
        return MediaPreference(
            scope_key=scope_key or "global", persona_id=persona_id, frequency=self.default_frequency,
            allow_stickers=self.default_frequency != "off", allow_generation=True,
            auto_collect=False, cooldown_seconds=DEFAULT_COOLDOWN_SECONDS,
        )

    def set_policy(
        self, *, scope_key: str, persona_id: str = "", frequency: str = "auto", allow_stickers: bool = True,
        allow_generation: bool = True, auto_collect: bool = False,
        cooldown_seconds: float = DEFAULT_COOLDOWN_SECONDS, preferred_character: str = "",
    ) -> MediaPreference:
        if not scope_key.strip():
            raise ValueError("scope_key is required.")
        freq = frequency if frequency in VALID_FREQUENCIES else "auto"
        pref = MediaPreference(
            scope_key=scope_key.strip()[:128], persona_id=str(persona_id or "").strip()[:64],
            frequency=freq, allow_stickers=bool(allow_stickers) and freq != "off",
            allow_generation=bool(allow_generation), auto_collect=bool(auto_collect),
            cooldown_seconds=max(0.0, min(86400.0, float(cooldown_seconds))),
            preferred_character=str(preferred_character or "").strip()[:64], updated_at=time.time(),
        )
        return self.store.upsert_preference(pref)

    def record_sent(self, sticker_id: str, scope_key: str = "") -> None:
        self.store.record_sticker_use(sticker_id, scope_key=scope_key)
        cfg = self._cfg()
        self.store.prune_old_receipts(
            retention_days=int(cfg.get("record_retention_days", 30) or 30),
            max_records=int(cfg.get("max_records", 5000) or 5000),
        )
