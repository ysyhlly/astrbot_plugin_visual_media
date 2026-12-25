"""SQLite tables & CRUD for Prompt Templates and Quota/Rate Limits (shares VisualStore DB)."""

from __future__ import annotations

import time
from typing import Any

from ..defaults import scopes_match
from .visual_store import VisualStore

BUILTIN_TEMPLATES: tuple[dict[str, Any], ...] = (
    {
        "template_id": "builtin_sticker_4x4",
        "name": "Q版四格表情包合图",
        "category": "sticker",
        "prompt": "2x2 chibi sticker sheet on pure white background, clean bold black outlines, expressive faces, {prompt}",
        "negative_prompt": "blurry, watermark, messy background, overlapping panels",
        "aspect_ratio": "1:1",
        "resolution": "2K",
        "tags": ["表情包", "Q版", "切图适用"],
    },
    {
        "template_id": "builtin_anime_portrait",
        "name": "日系赛璐璐角色立绘",
        "category": "character",
        "prompt": "high quality anime cel-shaded character portrait, soft natural daylight, crisp eyes, {prompt}",
        "negative_prompt": "lowres, extra limbs, distorted face, watermark",
        "aspect_ratio": "3:4",
        "resolution": "2K",
        "tags": ["立绘", "二次元", "角色"],
    },
    {
        "template_id": "builtin_watercolor_postcard",
        "name": "手账水彩风景明信片",
        "category": "scene",
        "prompt": "botanical editorial watercolor postcard illustration, warm paper grain, gentle sunlight, {prompt}",
        "negative_prompt": "harsh neon, 3d render, watermark, cluttered text",
        "aspect_ratio": "4:3",
        "resolution": "2K",
        "tags": ["明信片", "水彩", "治愈"],
    },
    {
        "template_id": "builtin_pixel_avatar",
        "name": "复古像素风头像",
        "category": "avatar",
        "prompt": "16-bit cozy pixel art portrait avatar, vibrant clean palette, crisp pixel edges, {prompt}",
        "negative_prompt": "blurry, anti-aliased, photo realistic, watermark",
        "aspect_ratio": "1:1",
        "resolution": "1K",
        "tags": ["像素", "头像", "复古"],
    },
)


class GovernanceStore:
    """Manages prompt_templates, quota_rules, and quota_usage tables on VisualStore."""

    def __init__(self, store: VisualStore) -> None:
        self.store = store

    def ensure_tables(self) -> None:
        with self.store.transaction() as conn:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS prompt_templates (
                    template_id TEXT PRIMARY KEY,
                    name TEXT NOT NULL,
                    category TEXT NOT NULL DEFAULT 'general',
                    prompt TEXT NOT NULL,
                    negative_prompt TEXT NOT NULL DEFAULT '',
                    aspect_ratio TEXT NOT NULL DEFAULT '1:1',
                    resolution TEXT NOT NULL DEFAULT '1K',
                    tags_json TEXT NOT NULL DEFAULT '[]',
                    is_builtin INTEGER NOT NULL DEFAULT 0,
                    use_count INTEGER NOT NULL DEFAULT 0,
                    updated_at REAL NOT NULL
                );
                CREATE TABLE IF NOT EXISTS quota_rules (
                    rule_id TEXT PRIMARY KEY,
                    scope_type TEXT NOT NULL DEFAULT 'group',
                    scope_id TEXT NOT NULL DEFAULT '',
                    daily_limit INTEGER NOT NULL DEFAULT 0,
                    period_seconds INTEGER NOT NULL DEFAULT 60,
                    max_requests INTEGER NOT NULL DEFAULT 0,
                    enabled INTEGER NOT NULL DEFAULT 1,
                    note TEXT NOT NULL DEFAULT '',
                    updated_at REAL NOT NULL
                );
                CREATE TABLE IF NOT EXISTS quota_usage (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    scope_type TEXT NOT NULL,
                    scope_id TEXT NOT NULL,
                    job_id TEXT NOT NULL DEFAULT '',
                    created_at REAL NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_quota_usage_scope ON quota_usage(scope_type, scope_id, created_at);
                CREATE INDEX IF NOT EXISTS idx_quota_usage_job ON quota_usage(job_id, scope_type);
                """
            )
        now = time.time()
        for item in BUILTIN_TEMPLATES:
            if self.get_template(item["template_id"]) is None:
                self.upsert_template({**item, "is_builtin": True, "updated_at": now})

    # ── Prompt Templates ──────────────────────────────────────────────────

    def _row_to_template(self, row: dict[str, Any]) -> dict[str, Any]:
        return {
            "template_id": row["template_id"],
            "name": row["name"],
            "category": row["category"],
            "prompt": row["prompt"],
            "negative_prompt": row["negative_prompt"],
            "aspect_ratio": row["aspect_ratio"],
            "resolution": row["resolution"],
            "tags": list(self.store.loads_json(row["tags_json"], [])),
            "is_builtin": bool(row["is_builtin"]),
            "use_count": int(row["use_count"] or 0),
            "updated_at": float(row["updated_at"]),
        }

    def list_templates(self, *, category: str = "", keyword: str = "") -> list[dict[str, Any]]:
        clauses: list[str] = []
        params: list[Any] = []
        if category:
            clauses.append("category = ?")
            params.append(category)
        if keyword:
            like = f"%{keyword}%"
            clauses.append("(name LIKE ? OR prompt LIKE ? OR tags_json LIKE ?)")
            params.extend([like, like, like])
        where = f" WHERE {' AND '.join(clauses)}" if clauses else ""
        rows = self.store.fetchall(
            f"SELECT * FROM prompt_templates{where} ORDER BY is_builtin ASC, use_count DESC, updated_at DESC",
            params,
        )
        return [self._row_to_template(r) for r in rows]

    def get_template(self, template_id: str) -> dict[str, Any] | None:
        row = self.store.fetchone("SELECT * FROM prompt_templates WHERE template_id = ?", (template_id,))
        return self._row_to_template(row) if row else None

    def upsert_template(self, data: dict[str, Any]) -> dict[str, Any]:
        now = float(data.get("updated_at") or time.time())
        tid = str(data["template_id"]).strip()
        existing = self.get_template(tid)
        use_count = int(data.get("use_count", existing["use_count"] if existing else 0))
        is_builtin = bool(data.get("is_builtin", existing["is_builtin"] if existing else False))
        self.store.execute(
            """
            INSERT OR REPLACE INTO prompt_templates (
                template_id, name, category, prompt, negative_prompt, aspect_ratio,
                resolution, tags_json, is_builtin, use_count, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                tid,
                str(data.get("name") or tid).strip()[:80],
                str(data.get("category") or "general").strip()[:32],
                str(data.get("prompt") or "").strip()[:4000],
                str(data.get("negative_prompt") or "").strip()[:1000],
                str(data.get("aspect_ratio") or "1:1").strip(),
                str(data.get("resolution") or "1K").strip(),
                self.store.dumps_json(list(data.get("tags") or [])),
                int(is_builtin),
                use_count,
                now,
            ),
        )
        res = self.get_template(tid)
        assert res is not None
        return res

    def delete_template(self, template_id: str) -> bool:
        cur = self.store.execute("DELETE FROM prompt_templates WHERE template_id = ?", (template_id,))
        return cur.rowcount > 0

    def increment_template_use(self, template_id: str) -> None:
        self.store.execute(
            "UPDATE prompt_templates SET use_count = use_count + 1, updated_at = ? WHERE template_id = ?",
            (time.time(), template_id),
        )

    # ── Quota Rules & Usage ───────────────────────────────────────────────

    def _row_to_rule(self, row: dict[str, Any]) -> dict[str, Any]:
        return {
            "rule_id": row["rule_id"],
            "scope_type": row["scope_type"],
            "scope_id": row["scope_id"],
            "daily_limit": int(row["daily_limit"] or 0),
            "period_seconds": int(row["period_seconds"] or 60),
            "max_requests": int(row["max_requests"] or 0),
            "enabled": bool(row["enabled"]),
            "note": row["note"],
            "updated_at": float(row["updated_at"]),
        }

    def list_rules(self) -> list[dict[str, Any]]:
        rows = self.store.fetchall("SELECT * FROM quota_rules ORDER BY updated_at DESC")
        return [self._row_to_rule(r) for r in rows]

    def upsert_rule(self, data: dict[str, Any]) -> dict[str, Any]:
        now = time.time()
        rid = str(data["rule_id"]).strip()
        self.store.execute(
            """
            INSERT OR REPLACE INTO quota_rules (
                rule_id, scope_type, scope_id, daily_limit, period_seconds, max_requests, enabled, note, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                rid,
                str(data.get("scope_type") or "group").strip(),
                str(data.get("scope_id") or "").strip()[:128],
                max(0, int(data.get("daily_limit") or 0)),
                max(5, int(data.get("period_seconds") or 60)),
                max(0, int(data.get("max_requests") or 0)),
                int(bool(data.get("enabled", True))),
                str(data.get("note") or "").strip()[:200],
                now,
            ),
        )
        row = self.store.fetchone("SELECT * FROM quota_rules WHERE rule_id = ?", (rid,))
        assert row is not None
        return self._row_to_rule(row)

    def delete_rule(self, rule_id: str) -> bool:
        cur = self.store.execute("DELETE FROM quota_rules WHERE rule_id = ?", (rule_id,))
        return cur.rowcount > 0

    def record_usage(self, scope_type: str, scope_id: str, *, job_id: str = "") -> None:
        self.store.execute(
            "INSERT INTO quota_usage (scope_type, scope_id, job_id, created_at) VALUES (?, ?, ?, ?)",
            (scope_type, scope_id, job_id, time.time()),
        )

    def delete_usage_by_job(self, job_id: str) -> int:
        if not job_id:
            return 0
        cur = self.store.execute("DELETE FROM quota_usage WHERE job_id = ?", (job_id,))
        return int(cur.rowcount or 0)

    def _matching_usage_scopes(self, targets: set[str]) -> list[str]:
        rows = self.store.fetchall("SELECT DISTINCT scope_id FROM quota_usage")
        return [
            str(r["scope_id"])
            for r in rows
            if any(scopes_match(str(r["scope_id"]), t) for t in targets)
        ]

    def count_usage(
        self,
        *,
        scope_type: str = "",
        scope_id: str = "",
        scope_ids: set[str] | list[str] | tuple[str, ...] | None = None,
        since_ts: float = 0.0,
        session_only: bool = False,
    ) -> int:
        clauses = ["created_at >= ?"]
        params: list[Any] = [since_ts]
        if scope_type:
            clauses.append("scope_type = ?")
            params.append(scope_type)
        targets = (
            {str(s).strip() for s in scope_ids if str(s or "").strip()}
            if scope_ids is not None
            else ({scope_id.strip()} if scope_id and scope_id.strip() else set())
        )
        if targets:
            # Session windows use the complete UMO, never the last component of another UMO.
            matched = list(targets) if session_only else self._matching_usage_scopes(targets)
            if not matched:
                return 0
            ph = ",".join("?" for _ in matched)
            clauses.append(f"scope_id IN ({ph})")
            params.extend(matched)
        if session_only and scope_type == "user":
            # With no UMO, only standalone user requests represent this session.
            clauses.append("""NOT EXISTS (SELECT 1 FROM quota_usage AS session
                               WHERE session.scope_type = 'group' AND session.job_id != ''
                                 AND session.job_id = quota_usage.job_id)""")
        expr = "COUNT(DISTINCT CASE WHEN job_id != '' THEN job_id ELSE CAST(id AS TEXT) END)"
        row = self.store.fetchone(f"SELECT {expr} AS cnt FROM quota_usage WHERE {' AND '.join(clauses)}", params)
        return int(row["cnt"]) if row else 0

    def usage_by_scope(self, *, since_ts: float) -> list[dict[str, Any]]:
        rows = self.store.fetchall(
            """
            SELECT scope_type, scope_id, COUNT(*) AS count, MAX(created_at) AS last_used_at
            FROM quota_usage
            WHERE created_at >= ?
            GROUP BY scope_type, scope_id
            ORDER BY count DESC
            LIMIT 50
            """,
            (since_ts,),
        )
        return [
            {
                "scope_type": r["scope_type"],
                "scope_id": r["scope_id"],
                "count": int(r["count"]),
                "last_used_at": float(r["last_used_at"]),
            }
            for r in rows
        ]

    def reset_usage(self, *, scope_id: str = "") -> int:
        if scope_id:
            matched = self._matching_usage_scopes({scope_id.strip()})
            if not matched:
                return 0
            ph = ",".join("?" for _ in matched)
            cur = self.store.execute(f"DELETE FROM quota_usage WHERE scope_id IN ({ph})", matched)
        else:
            cur = self.store.execute("DELETE FROM quota_usage")
        return int(cur.rowcount or 0)
