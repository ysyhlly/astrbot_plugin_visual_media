"""Unified WAL SQLite store for stickers, embeddings, characters, jobs, and preferences."""

from __future__ import annotations

import sqlite3
import time
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

from chat_dynamics.sdk import SQLiteStore

from ..defaults import scopes_match, sticker_scope_matches
from ..models import CharacterProfile, ImageJob, MediaPreference, StickerEntry


class VisualStore(SQLiteStore):
    """Slim SQLite persistence layer for all visual_media domain entities."""

    def __init__(self, db_path: str | Path) -> None:
        super().__init__(db_path, schema_version=2)

    @contextmanager
    def pending_transaction(self) -> Iterator[sqlite3.Connection]:
        """Late image workers must never reopen a closed runtime store."""
        with self._lock:
            if self._conn is None:
                raise RuntimeError("Sticker store is closed.")
            with self.transaction() as db:
                yield db

    def _apply_schema(self, conn: sqlite3.Connection, current_version: int) -> None:
        conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS stickers (
                sticker_id TEXT PRIMARY KEY,
                sha256 TEXT NOT NULL UNIQUE,
                phash TEXT NOT NULL DEFAULT '',
                file_path TEXT NOT NULL,
                category TEXT NOT NULL DEFAULT 'general',
                description TEXT NOT NULL DEFAULT '',
                overlay_text TEXT NOT NULL DEFAULT '',
                tags_json TEXT NOT NULL DEFAULT '[]',
                scenes_json TEXT NOT NULL DEFAULT '[]',
                emotions_json TEXT NOT NULL DEFAULT '[]',
                character TEXT NOT NULL DEFAULT '',
                scope_mode TEXT NOT NULL DEFAULT 'public',
                origin_scope TEXT NOT NULL DEFAULT '',
                width INTEGER NOT NULL DEFAULT 0,
                height INTEGER NOT NULL DEFAULT 0,
                img_format TEXT NOT NULL DEFAULT '',
                byte_size INTEGER NOT NULL DEFAULT 0,
                is_favorite INTEGER NOT NULL DEFAULT 0,
                use_count INTEGER NOT NULL DEFAULT 0,
                last_used_at REAL NOT NULL DEFAULT 0,
                created_at REAL NOT NULL,
                updated_at REAL NOT NULL
            );
            CREATE INDEX IF NOT EXISTS idx_stickers_category ON stickers(category);
            CREATE INDEX IF NOT EXISTS idx_stickers_character ON stickers(character);
            CREATE INDEX IF NOT EXISTS idx_stickers_scope ON stickers(scope_mode);
            CREATE INDEX IF NOT EXISTS idx_stickers_phash ON stickers(phash);

            CREATE TABLE IF NOT EXISTS sticker_embeddings (
                sticker_id TEXT PRIMARY KEY,
                vector_json TEXT NOT NULL,
                dim INTEGER NOT NULL,
                model_sig TEXT NOT NULL DEFAULT 'default',
                updated_at REAL NOT NULL,
                FOREIGN KEY (sticker_id) REFERENCES stickers(sticker_id) ON DELETE CASCADE
            );

            CREATE TABLE IF NOT EXISTS character_profiles (
                key TEXT PRIMARY KEY,
                name TEXT NOT NULL,
                appearance TEXT NOT NULL DEFAULT '',
                style TEXT NOT NULL DEFAULT '',
                references_json TEXT NOT NULL DEFAULT '[]',
                isolate_references INTEGER NOT NULL DEFAULT 0,
                updated_at REAL NOT NULL
            );

            CREATE TABLE IF NOT EXISTS generation_jobs (
                job_id TEXT PRIMARY KEY,
                mode TEXT NOT NULL DEFAULT 'generate',
                status TEXT NOT NULL DEFAULT 'queued',
                prompt TEXT NOT NULL,
                character_key TEXT NOT NULL DEFAULT '',
                provider_id TEXT NOT NULL DEFAULT 'builtin',
                model TEXT NOT NULL DEFAULT '',
                aspect_ratio TEXT NOT NULL DEFAULT '1:1',
                resolution TEXT NOT NULL DEFAULT '1K',
                reference_paths_json TEXT NOT NULL DEFAULT '[]',
                output_paths_json TEXT NOT NULL DEFAULT '[]',
                text_response TEXT NOT NULL DEFAULT '',
                check_result_json TEXT,
                error TEXT NOT NULL DEFAULT '',
                requester_scope TEXT NOT NULL DEFAULT '',
                created_at REAL NOT NULL,
                updated_at REAL NOT NULL
            );
            CREATE INDEX IF NOT EXISTS idx_jobs_status ON generation_jobs(status, created_at);

            CREATE TABLE IF NOT EXISTS media_preferences (
                scope_key TEXT NOT NULL,
                persona_id TEXT NOT NULL DEFAULT '',
                frequency TEXT NOT NULL DEFAULT 'auto',
                allow_stickers INTEGER NOT NULL DEFAULT 1,
                allow_generation INTEGER NOT NULL DEFAULT 1,
                auto_collect INTEGER NOT NULL DEFAULT 0,
                cooldown_seconds REAL NOT NULL DEFAULT 120.0,
                preferred_character TEXT NOT NULL DEFAULT '',
                updated_at REAL NOT NULL,
                PRIMARY KEY (scope_key, persona_id)
            );

            CREATE TABLE IF NOT EXISTS media_receipts (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                scope_key TEXT NOT NULL,
                sticker_id TEXT NOT NULL,
                sha256 TEXT NOT NULL DEFAULT '',
                phash TEXT NOT NULL DEFAULT '',
                created_at REAL NOT NULL
            );
            CREATE INDEX IF NOT EXISTS idx_receipts_scope ON media_receipts(scope_key, created_at);
            """
        )
        columns = {r[1] for r in conn.execute("PRAGMA table_info(generation_jobs)")}
        if "requester_user" not in columns:
            conn.execute("ALTER TABLE generation_jobs ADD COLUMN requester_user TEXT NOT NULL DEFAULT ''")
        if "retry_json" not in columns:
            conn.execute("ALTER TABLE generation_jobs ADD COLUMN retry_json TEXT")

    # ── Stickers ──────────────────────────────────────────────────────────

    def _row_to_sticker(self, row: dict[str, Any]) -> StickerEntry:
        return StickerEntry(
            sticker_id=row["sticker_id"],
            sha256=row["sha256"],
            file_path=row["file_path"],
            category=row["category"],
            description=row["description"],
            overlay_text=row["overlay_text"],
            tags=list(self.loads_json(row["tags_json"], [])),
            scenes=list(self.loads_json(row["scenes_json"], [])),
            emotions=list(self.loads_json(row["emotions_json"], [])),
            character=row["character"],
            scope_mode=row["scope_mode"],
            origin_scope=row["origin_scope"],
            phash=row["phash"],
            width=int(row["width"] or 0),
            height=int(row["height"] or 0),
            img_format=row["img_format"],
            byte_size=int(row["byte_size"] or 0),
            is_favorite=bool(row["is_favorite"]),
            use_count=int(row["use_count"] or 0),
            last_used_at=float(row["last_used_at"] or 0.0),
            created_at=float(row["created_at"]),
            updated_at=float(row["updated_at"]),
        )

    def upsert_sticker(self, entry: StickerEntry) -> StickerEntry:
        self.execute(
            """
            INSERT INTO stickers (
                sticker_id, sha256, phash, file_path, category, description, overlay_text,
                tags_json, scenes_json, emotions_json, character, scope_mode, origin_scope,
                width, height, img_format, byte_size, is_favorite, use_count, last_used_at,
                created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(sticker_id) DO UPDATE SET
                phash=excluded.phash,
                file_path=excluded.file_path,
                category=excluded.category,
                description=excluded.description,
                overlay_text=excluded.overlay_text,
                tags_json=excluded.tags_json,
                scenes_json=excluded.scenes_json,
                emotions_json=excluded.emotions_json,
                character=excluded.character,
                scope_mode=excluded.scope_mode,
                origin_scope=excluded.origin_scope,
                width=excluded.width,
                height=excluded.height,
                img_format=excluded.img_format,
                byte_size=excluded.byte_size,
                is_favorite=excluded.is_favorite,
                use_count=excluded.use_count,
                last_used_at=excluded.last_used_at,
                updated_at=excluded.updated_at
            """,
            (
                entry.sticker_id,
                entry.sha256,
                entry.phash,
                entry.file_path,
                entry.category,
                entry.description,
                entry.overlay_text,
                self.dumps_json(entry.tags),
                self.dumps_json(entry.scenes),
                self.dumps_json(entry.emotions),
                entry.character,
                entry.scope_mode,
                entry.origin_scope,
                entry.width,
                entry.height,
                entry.img_format,
                entry.byte_size,
                int(entry.is_favorite),
                entry.use_count,
                entry.last_used_at,
                entry.created_at,
                entry.updated_at,
            ),
        )
        return entry

    def get_sticker(self, sticker_id: str) -> StickerEntry | None:
        row = self.fetchone("SELECT * FROM stickers WHERE sticker_id = ?", (sticker_id,))
        return self._row_to_sticker(row) if row else None

    def get_sticker_by_sha256(self, sha256: str) -> StickerEntry | None:
        row = self.fetchone("SELECT * FROM stickers WHERE sha256 = ?", (sha256,))
        return self._row_to_sticker(row) if row else None

    def list_stickers(
        self,
        *,
        category: str = "",
        character: str = "",
        scope_mode: str = "",
        favorite_only: bool = False,
        keyword: str = "",
        limit: int = 50,
        offset: int = 0,
    ) -> dict[str, Any]:
        clauses: list[str] = []
        params: list[Any] = []
        if category:
            clauses.append("category = ?")
            params.append(category)
        if character:
            clauses.append("character = ?")
            params.append(character)
        if scope_mode:
            clauses.append("scope_mode = ?")
            params.append(scope_mode)
        if favorite_only:
            clauses.append("is_favorite = 1")
        if keyword:
            like = f"%{keyword}%"
            clauses.append("(description LIKE ? OR overlay_text LIKE ? OR tags_json LIKE ? OR character LIKE ?)")
            params.extend([like, like, like, like])
        where = " AND ".join(clauses)
        page = self.paginate(
            "stickers",
            where=where,
            params=params,
            order_by="is_favorite DESC, updated_at DESC",
            limit=limit,
            offset=offset,
        )
        page["items"] = [self._row_to_sticker(r).to_dict() for r in page["items"]]
        return page

    def all_stickers(
        self,
        *,
        scope_modes: tuple[str, ...] | None = None,
        character: str = "",
        origin_scope: str | None = None,
    ) -> list[StickerEntry]:
        clauses: list[str] = []
        params: list[Any] = []
        if scope_modes:
            placeholders = ",".join("?" for _ in scope_modes)
            clauses.append(f"scope_mode IN ({placeholders})")
            params.extend(scope_modes)
        if character:
            clauses.append("character = ?")
            params.append(character)
        if origin_scope is not None and not origin_scope:
            clauses.append("scope_mode != 'group'")
        where = f" WHERE {' AND '.join(clauses)}" if clauses else ""
        rows = self.fetchall(f"SELECT * FROM stickers{where} ORDER BY updated_at DESC", params)
        items = [self._row_to_sticker(r) for r in rows]
        if origin_scope:
            items = [s for s in items if s.scope_mode != "group" or sticker_scope_matches(s.origin_scope, origin_scope)]
        return items

    def delete_sticker(self, sticker_id: str) -> bool:
        cur = self.execute("DELETE FROM stickers WHERE sticker_id = ?", (sticker_id,))
        return cur.rowcount > 0

    def remove_sticker_from_characters(self, sticker_id: str) -> int:
        updated = 0
        for profile in self.list_characters():
            if sticker_id in profile.references:
                profile.references = [r for r in profile.references if r != sticker_id]
                profile.updated_at = time.time()
                self.upsert_character(profile)
                updated += 1
        return updated

    def prune_old_receipts(self, *, retention_days: int = 30, max_records: int = 5000) -> int:
        removed = 0
        if retention_days > 0:
            cutoff = time.time() - float(retention_days) * 86400.0
            cur = self.execute("DELETE FROM media_receipts WHERE created_at < ?", (cutoff,))
            removed += max(0, int(cur.rowcount or 0))
        if max_records > 0:
            cur2 = self.execute(
                "DELETE FROM media_receipts WHERE id NOT IN "
                "(SELECT id FROM media_receipts ORDER BY created_at DESC, id DESC LIMIT ?)",
                (int(max_records),),
            )
            removed += max(0, int(cur2.rowcount or 0))
        return removed

    def record_sticker_use(self, sticker_id: str, scope_key: str = "") -> None:
        now = time.time()
        entry = self.get_sticker(sticker_id)
        if entry is None:
            return
        self.execute(
            "UPDATE stickers SET use_count = use_count + 1, last_used_at = ?, updated_at = ? WHERE sticker_id = ?",
            (now, now, sticker_id),
        )
        if scope_key:
            self.execute(
                "INSERT INTO media_receipts (scope_key, sticker_id, sha256, phash, created_at) VALUES (?, ?, ?, ?, ?)",
                (scope_key, entry.sticker_id, entry.sha256, entry.phash, now),
            )

    def recent_receipts(self, scope_key: str, *, since_ts: float) -> list[dict[str, Any]]:
        if not scope_key:
            return []
        rows = self.fetchall("SELECT * FROM media_receipts WHERE created_at >= ? ORDER BY created_at DESC", (since_ts,))
        return [r for r in rows if scopes_match(str(r.get("scope_key") or ""), scope_key)]

    # ── Embeddings ────────────────────────────────────────────────────────

    def save_embedding(self, sticker_id: str, vector: list[float], model_sig: str = "default") -> None:
        self.execute(
            """
            INSERT OR REPLACE INTO sticker_embeddings (sticker_id, vector_json, dim, model_sig, updated_at)
            VALUES (?, ?, ?, ?, ?)
            """,
            (sticker_id, self.dumps_json(vector), len(vector), model_sig, time.time()),
        )

    def get_embeddings(self, sticker_ids: list[str] | None = None) -> dict[str, list[float]]:
        if sticker_ids is not None:
            if not sticker_ids:
                return {}
            placeholders = ",".join("?" for _ in sticker_ids)
            rows = self.fetchall(
                f"SELECT sticker_id, vector_json FROM sticker_embeddings WHERE sticker_id IN ({placeholders})",
                sticker_ids,
            )
        else:
            rows = self.fetchall("SELECT sticker_id, vector_json FROM sticker_embeddings")
        out: dict[str, list[float]] = {}
        for row in rows:
            vec = self.loads_json(row["vector_json"], None)
            if isinstance(vec, list) and vec:
                out[row["sticker_id"]] = [float(x) for x in vec]
        return out

    # ── Character Profiles ────────────────────────────────────────────────

    def _row_to_profile(self, row: dict[str, Any]) -> CharacterProfile:
        return CharacterProfile(
            key=row["key"],
            name=row["name"],
            appearance=row["appearance"],
            style=row["style"],
            references=list(self.loads_json(row["references_json"], [])),
            isolate_references=bool(row["isolate_references"]),
            updated_at=float(row["updated_at"]),
        )

    def upsert_character(self, profile: CharacterProfile) -> CharacterProfile:
        self.execute(
            """
            INSERT OR REPLACE INTO character_profiles
            (key, name, appearance, style, references_json, isolate_references, updated_at)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (
                profile.key,
                profile.name,
                profile.appearance,
                profile.style,
                self.dumps_json(profile.references),
                int(profile.isolate_references),
                profile.updated_at,
            ),
        )
        return profile

    def get_character(self, key: str) -> CharacterProfile | None:
        row = self.fetchone("SELECT * FROM character_profiles WHERE key = ?", (key,))
        return self._row_to_profile(row) if row else None

    def list_characters(self) -> list[CharacterProfile]:
        rows = self.fetchall("SELECT * FROM character_profiles ORDER BY key ASC")
        return [self._row_to_profile(r) for r in rows]

    def delete_character(self, key: str) -> bool:
        cur = self.execute("DELETE FROM character_profiles WHERE key = ?", (key,))
        return cur.rowcount > 0

    # ── Generation Jobs ───────────────────────────────────────────────────

    def _row_to_job(self, row: dict[str, Any]) -> ImageJob:
        return ImageJob(
            job_id=row["job_id"], mode=row["mode"], status=row["status"], prompt=row["prompt"],
            character_key=row["character_key"],
            provider_id=row["provider_id"],
            model=row["model"],
            aspect_ratio=row["aspect_ratio"],
            resolution=row["resolution"],
            reference_paths=list(self.loads_json(row["reference_paths_json"], [])),
            output_paths=list(self.loads_json(row["output_paths_json"], [])),
            text_response=row["text_response"],
            check_result=self.loads_json(row["check_result_json"], None),
            error=row["error"],
            requester_scope=row["requester_scope"],
            requester_user=row["requester_user"],
            retry_snapshot=self.loads_json(row["retry_json"], None),
            created_at=float(row["created_at"]), updated_at=float(row["updated_at"]),
        )

    def upsert_job(self, job: ImageJob) -> ImageJob:
        self.execute(
            """
            INSERT OR REPLACE INTO generation_jobs (
                job_id, mode, status, prompt, character_key, provider_id, model,
                aspect_ratio, resolution, reference_paths_json, output_paths_json,
                text_response, check_result_json, error, requester_scope, created_at, updated_at,
                requester_user, retry_json
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                job.job_id, job.mode, job.status, job.prompt,
                job.character_key, job.provider_id, job.model, job.aspect_ratio, job.resolution,
                self.dumps_json(job.reference_paths),
                self.dumps_json(job.output_paths),
                job.text_response,
                self.dumps_json(job.check_result) if job.check_result is not None else None,
                job.error, job.requester_scope, job.created_at, job.updated_at,
                job.requester_user, self.dumps_json(job.retry_snapshot) if job.retry_snapshot else None,
            ),
        )
        return job

    def get_job(self, job_id: str) -> ImageJob | None:
        row = self.fetchone("SELECT * FROM generation_jobs WHERE job_id = ?", (job_id,))
        return self._row_to_job(row) if row else None

    def list_jobs(
        self,
        *,
        status: str = "",
        character_key: str = "",
        requester_scope: str = "",
        requester_user: str = "",
        limit: int = 30,
        offset: int = 0,
    ) -> dict[str, Any]:
        clauses: list[str] = []
        params: list[Any] = []
        if status:
            clauses.append("status = ?")
            params.append(status)
        if character_key:
            clauses.append("character_key = ?")
            params.append(character_key)
        if requester_scope:
            clauses.append("requester_scope = ?")
            params.append(requester_scope)
        if requester_user:
            clauses.append("requester_user = ?")
            params.append(requester_user)
        page = self.paginate(
            "generation_jobs",
            where=" AND ".join(clauses),
            params=params,
            order_by="created_at DESC",
            limit=limit,
            offset=offset,
        )
        page["items"] = [self._row_to_job(r).to_dict() for r in page["items"]]
        return page

    def prune_old_jobs(self, *, max_records: int = 500) -> int:
        if max_records <= 0:
            return 0
        cur = self.execute(
            "DELETE FROM generation_jobs WHERE status IN ('completed','failed') AND job_id NOT IN "
            "(SELECT job_id FROM generation_jobs ORDER BY created_at DESC LIMIT ?)",
            (int(max_records),),
        )
        return max(0, int(cur.rowcount or 0))

    def delete_job(self, job_id: str) -> bool:
        cur = self.execute("DELETE FROM generation_jobs WHERE job_id = ?", (job_id,))
        return cur.rowcount > 0

    # ── Preferences ───────────────────────────────────────────────────────

    def _row_to_pref(self, row: dict[str, Any]) -> MediaPreference:
        return MediaPreference(
            scope_key=row["scope_key"],
            persona_id=row["persona_id"],
            frequency=row["frequency"],
            allow_stickers=bool(row["allow_stickers"]),
            allow_generation=bool(row["allow_generation"]),
            auto_collect=bool(row["auto_collect"]),
            cooldown_seconds=float(row["cooldown_seconds"]),
            preferred_character=row["preferred_character"],
            updated_at=float(row["updated_at"]),
        )

    def upsert_preference(self, pref: MediaPreference) -> MediaPreference:
        self.execute(
            """
            INSERT OR REPLACE INTO media_preferences (
                scope_key, persona_id, frequency, allow_stickers, allow_generation,
                auto_collect, cooldown_seconds, preferred_character, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                pref.scope_key,
                pref.persona_id,
                pref.frequency,
                int(pref.allow_stickers),
                int(pref.allow_generation),
                int(pref.auto_collect),
                pref.cooldown_seconds,
                pref.preferred_character,
                pref.updated_at,
            ),
        )
        return pref

    def get_preference(self, scope_key: str, persona_id: str = "") -> MediaPreference | None:
        for pid in ([persona_id, ""] if persona_id else [""]):
            row = self.fetchone("SELECT * FROM media_preferences WHERE scope_key = ? AND persona_id = ?", (scope_key, pid))
            if row:
                return self._row_to_pref(row)
            if scope_key:
                for cand in self.fetchall("SELECT * FROM media_preferences WHERE persona_id = ?", (pid,)):
                    if scopes_match(str(cand.get("scope_key") or ""), scope_key):
                        return self._row_to_pref(cand)
        return None

    def list_preferences(self) -> list[MediaPreference]:
        rows = self.fetchall("SELECT * FROM media_preferences ORDER BY updated_at DESC")
        return [self._row_to_pref(r) for r in rows]

    def delete_preference(self, scope_key: str, persona_id: str = "") -> bool:
        cur = self.execute(
            "DELETE FROM media_preferences WHERE scope_key = ? AND persona_id = ?",
            (scope_key, persona_id),
        )
        return cur.rowcount > 0

    def facet_counts(self) -> dict[str, dict[str, int]]:
        cats = {
            str(r["category"] or "general"): int(r["cnt"])
            for r in self.fetchall("SELECT category, COUNT(*) AS cnt FROM stickers GROUP BY category")
        }
        chars = {
            str(r["character"] or ""): int(r["cnt"])
            for r in self.fetchall("SELECT character, COUNT(*) AS cnt FROM stickers WHERE character != '' GROUP BY character")
        }
        scopes = {
            str(r["scope_mode"] or "public"): int(r["cnt"])
            for r in self.fetchall("SELECT scope_mode, COUNT(*) AS cnt FROM stickers GROUP BY scope_mode")
        }
        return {"categories": cats, "characters": chars, "scopes": scopes}

    def summary_counts(self) -> dict[str, int]:
        def _cnt(table: str) -> int:
            row = self.fetchone(f"SELECT COUNT(*) AS cnt FROM {table}")
            return int(row["cnt"]) if row else 0

        return {
            "stickers": _cnt("stickers"),
            "embeddings": _cnt("sticker_embeddings"),
            "characters": _cnt("character_profiles"),
            "jobs": _cnt("generation_jobs"),
            "preferences": _cnt("media_preferences"),
        }
