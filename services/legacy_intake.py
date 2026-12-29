"""Compatibility path for existing manual-review and bulk intake installations."""

from __future__ import annotations

import asyncio
import logging
from typing import Any

from chat_dynamics.sdk import TurnEvent

logger = logging.getLogger("visual_media.legacy_intake")


class LegacyIntake:
    """Retain original collection policy when role-based intake is not configured."""

    async def _collect_inbound_attachments(
        self, items: list[dict[str, Any]], *, scope_key: str, persona_id: str, target_scope_mode: str, proxy: str, max_bytes: int
    ) -> None:
        for item in items:
            try:
                if not await self._collection_allowed(scope_key, persona_id, target_scope_mode):
                    return
                if target_scope_mode == "pending" and not await self.library.pending.available():
                    return
                if self.handle.disposed:
                    return
                img_bytes = await self._load_attachment_bytes(item, proxy=proxy, max_bytes=max_bytes)
                if not await self._collection_allowed(scope_key, persona_id, target_scope_mode):
                    return
                img_b64 = str(item.get("base64") or "")
                if not img_bytes and not img_b64.strip():
                    continue
                await self.library.collect_sticker(
                    image_bytes=img_bytes, image_base64="" if img_bytes else img_b64,
                    category=str(item.get("category") or "general"), description=str(item.get("description") or ""),
                    overlay_text=str(item.get("overlay_text") or ""), scope_mode=target_scope_mode, origin_scope=scope_key,
                    automatic_pending=target_scope_mode == "pending",
                )
            except Exception as exc:
                logger.debug("Auto-collect sticker skipped: %s", type(exc).__name__)

    async def _collection_allowed(self, scope_key: str, persona_id: str, target: str) -> bool:
        cfg = self._cfg()
        if self.handle.disposed or cfg.get("sticker_intake") == "persona_qq" or (target == "group" and cfg.get("audit_required") is not False):
            return False
        if not self._target_allowed(
            scope_key, mode=str(cfg.get("steal_target_filter_mode", "whitelist_first")),
            whitelist=list(cfg.get("steal_target_whitelist") or []),
            blacklist=list(cfg.get("steal_target_blacklist") or []),
        ):
            return False
        if cfg.get("auto_collect_stickers", self.auto_collect_default):
            return True
        policy = await asyncio.to_thread(self.library.get_policy, scope_key, persona_id)
        return not self.handle.disposed and policy.auto_collect

    async def _legacy_collect(self, event: TurnEvent, scope_key: str, attachments: list[Any]) -> None:
        cfg = self._cfg()
        persona_id = event.persona_id
        parts = scope_key.split(":")
        known_group = (len(parts) == 3 and bool(parts[0]) and parts[1].lower() in {"groupmessage", "group"}
                       and bool(event.group_id) and parts[2] in (event.group_id, f"{event.sender_id}_{event.group_id}"))
        target_scope_mode = "group" if known_group and cfg.get("audit_required") is False else "pending"
        if not await self._collection_allowed(scope_key, persona_id, target_scope_mode):
            return
        items = [dict(it) for it in attachments[:3] if isinstance(it, dict)]
        if not items:
            return
        if target_scope_mode == "pending":
            try:
                if not await asyncio.wait_for(self.library.pending.available(), timeout=0.05):
                    return
            except asyncio.TimeoutError:
                return
        if self.handle.disposed:
            return
        proxy = str(cfg.get("proxy") or "").strip()
        max_bytes = max(1, min(64, int(cfg.get("upload_max_mb", 20) or 20))) * 1024 * 1024
        done_evt = asyncio.Event()
        self._bg_collect_events.add(done_evt)

        def _finish() -> None:
            done_evt.set()
            self._bg_collect_events.discard(done_evt)

        async def _run_collect() -> None:
            try:
                await self._collect_inbound_attachments(
                    items, scope_key=scope_key, persona_id=persona_id, target_scope_mode=target_scope_mode, proxy=proxy, max_bytes=max_bytes
                )
            finally:
                _finish()

        # Pending stickers require no model work. Backpressure from the I/O pool is final.
        submit_io = getattr(self.handle, "submit_io", None)
        if target_scope_mode == "pending" and callable(submit_io):
            try:
                if not submit_io(_run_collect, name="visual:auto_collect", timeout=45.0, on_drop=_finish):
                    _finish()
            except Exception as exc:
                _finish()
                logger.debug("Auto-collect I/O skipped: %s", type(exc).__name__)
            return
        submit_bg = getattr(getattr(self.handle, "llm", None), "submit_background", None)
        if callable(submit_bg):
            try:
                try:
                    accepted = bool(submit_bg(_run_collect, name=f"visual:auto_collect:{scope_key}", timeout=45.0, on_drop=_finish))
                except TypeError:
                    accepted = bool(submit_bg(_run_collect, name=f"visual:auto_collect:{scope_key}", timeout=45.0))
                if not accepted:
                    _finish()
                return
            except Exception as exc:
                logger.debug("Auto-collect submit_background fallback: %s", exc)
        if len(self._bg_collect_tasks) >= 16:
            _finish()
            return
        task = asyncio.create_task(_run_collect(), name=f"visual:auto_collect:{scope_key}")
        self._bg_collect_tasks.add(task)
        task.add_done_callback(self._bg_collect_tasks.discard)
