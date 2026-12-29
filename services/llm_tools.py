"""LLM tool wrappers and SDK v2 context/reply hooks for stickers and image generation."""

from __future__ import annotations

import asyncio
import logging
import re
from pathlib import Path
from typing import Any
from urllib.parse import unquote, urlsplit

from chat_dynamics.sdk import MIDDLEWARE_NAMES, ExtensionHandle, ReplyContext, ReplyDraft, ReplySentEvent, TurnEvent

from ..defaults import MAX_IMAGE_BYTES, sticker_scope_matches
from ..store.feedback_store import StickerFeedbackStore, normalize_delivery, receipt_ids
from . import sticker_choices, sticker_intent
from .generation_service import GenerationService
from .legacy_intake import LegacyIntake
from .persona_intake import PersonaIntake
from .sticker_library import StickerLibraryService
from .templates_limits import _scope_candidates, format_deny_reason
from .url_guard import UnsafeImageURLError, fetch_safe_image_bytes

logger = logging.getLogger("visual_media.llm_tools")

EDIT_GUIDANCE = "此工具只支持图库图片 ID 和角色档案。要改聊天图片，请附带或引用原图并发送 /改图 <修改要求>。"

_MEME_TAG_RE = re.compile(r"\[\s*MEME\s*[:：]\s*([A-Za-z0-9_-]+)\s*\]", re.IGNORECASE)
_ANY_MEME_TAG_RE = re.compile(r"\[\s*MEME(?:\s*[:：][^\]\n]{0,80})?\s*\]", re.IGNORECASE)
_BRACKETED = re.compile(r"[\[［][^\[\]\r\n［］]{1,90}[\]］]")
_FORMAT_CHARS = re.compile(r"[\u200b-\u200d\u2060\ufeff]")
_CONTROL_LETTERS = str.maketrans({"М": "M", "Е": "E", "Μ": "M", "Ε": "E", "Ｍ": "M", "Ｅ": "E"})


def _clean_alias_tag(match: re.Match[str]) -> str:
    """Tolerate invisible separators within model controls, never rewrite ordinary text."""
    raw = match.group()
    # The model sometimes spells MEME with a Cyrillic Е. Never rewrite the ID.
    token = _FORMAT_CHARS.sub("", raw[1:-1]).lstrip()
    candidate = "[" + token[:4].translate(_CONTROL_LETTERS) + token[4:] + "]"
    return candidate if _ANY_MEME_TAG_RE.fullmatch(candidate) else raw


_POS_REACTION_RE = re.compile(r"哈哈|笑死|好可爱|可爱|好图|偷了|收了|草|绝了|👍|😂|🤣|❤️|😍", re.IGNORECASE)
_NEG_REACTION_RE = re.compile(r"什么鬼|看不懂|发错|别发图|别发表情|闭嘴|刷屏", re.IGNORECASE)


class VisualToolSuite(LegacyIntake):
    """Provides LLM tool functions and SDK v2 pipeline hooks for visual_media."""

    def __init__(
        self,
        handle: ExtensionHandle,
        library: StickerLibraryService,
        generation: GenerationService,
        *,
        auto_collect_default: bool = False,
        config_getter: Any = None,
        feedback_store: Any = None,
    ) -> None:
        self.handle = handle
        self.library = library
        self.generation = generation
        self.auto_collect_default = auto_collect_default
        self._config_getter = config_getter
        self.feedback_store = feedback_store
        self._bg_collect_tasks: set[asyncio.Task[Any]] = set()
        self._bg_collect_events: set[asyncio.Event] = set()
        self.intake = PersonaIntake(self)

    def _cfg(self) -> dict[str, Any]:
        val = self._config_getter() if callable(self._config_getter) else None
        return val if isinstance(val, dict) else {}

    @staticmethod
    def _target_allowed(scope_key: str, *, mode: str, whitelist: list[Any], blacklist: list[Any],
                        group_id: str = "", group_alias: str = "") -> bool:
        cands = _scope_candidates(scope_key)
        if group_alias:
            cands.add(group_alias)
        if not cands:
            return True
        wl = {str(x).strip() for x in whitelist if str(x).strip()}
        bl = {str(x).strip() for x in blacklist if str(x).strip()}
        if group_id and group_id not in cands and group_id in bl:
            return False
        if mode == "blacklist_first":
            if cands & bl:
                return False
            return not wl or bool(cands & wl)
        if wl:
            return bool(cands & wl)
        return not bool(cands & bl)

    def _send_target_allowed(self, cfg: dict[str, Any], umo: str, group_id: str = "") -> bool:
        scope = umo or group_id
        parts = scope.split(":")
        if len(parts) == 3 and parts[1].lower() in {"group", "groupmessage"}:
            # AstrBot may bind a session to a member as <sender>_<group>.
            group = parts[2].rsplit("_", 1)[-1]
        else:
            group = ""
        return self._target_allowed(
            scope, group_id=group_id, mode=str(cfg.get("send_target_filter_mode", "whitelist_first")),
            whitelist=list(cfg.get("send_target_whitelist") or []),
            blacklist=list(cfg.get("send_target_blacklist") or []),
            group_alias=group,
        )

    @staticmethod
    def _sticker_visible_in_scope(entry: Any, scope_key: str) -> bool:
        if entry.scope_mode not in {"public", "group"}:
            return False
        if entry.scope_mode == "group":
            if not scope_key or not entry.origin_scope:
                return False
            return sticker_scope_matches(entry.origin_scope, scope_key)
        return True

    def register_hooks(self) -> None:
        """Attach SDK v2 middleware and event listeners."""
        self.handle.use("before_reply_context", self.before_reply_context, priority=40)
        if "finalize_reply_context" in MIDDLEWARE_NAMES:
            self.handle.use("finalize_reply_context", self.finalize_reply_context, priority=40)
            sticker_choices.log_ready(self._cfg())
        self.handle.use("after_reply_draft", self.after_reply_draft, priority=40)
        self.handle.on("after_reply_sent", self.after_reply_sent, priority=50)
        self.handle.on("on_turn_ingested", self.on_turn_ingested, priority=60)
        self.handle.on("on_persona_changed", self.intake.invalidate, priority=60)
        self.intake.announce()

    # ── SDK v2 Pipeline Hooks ─────────────────────────────────────────────

    def _preview_limit(self, ctx: ReplyContext, cfg: dict[str, Any]) -> int:
        if not bool(cfg.get("llm_joint_reply", True)) or not bool(cfg.get("auto_send_meme", True)):
            return 0
        if not self._send_target_allowed(cfg, ctx.umo, ctx.group_id):
            return 0
        return sticker_choices.preview_limit(ctx, cfg)

    async def before_reply_context(self, ctx: ReplyContext) -> ReplyContext:
        """Retrieve once, deferring group suggestions until Core knows the final expression."""
        tier = str(ctx.extra.get("context_tier") or "full").strip().lower()
        decision = ctx.extra.get("decision")
        decision_action = str(decision.get("action") or "").strip().lower() if isinstance(decision, dict) else ""
        group = sticker_intent.group_turn(ctx)
        if group and sticker_intent.declines_images(ctx):
            if decision_action not in {"close", "ignore"} and not ctx.extra.get("multi_speaker_ambient"):
                ctx.add_block("visual_boundary", "本轮只用文字，有问题就照常回答。对方在限制你的配图，不反过来要求对方。")
            return ctx
        if decision_action == "close" or (group and not sticker_intent.eligible(ctx)):
            return ctx
        if not group and tier == "minimal" and not any(
            word in ctx.trigger_text for word in ("哈哈", "笑死", "呜呜", "绷不住", "好耶", "贴贴")
        ):
            return ctx
        max_cand = self._preview_limit(ctx, self._cfg())
        if not max_cand:
            return ctx
        scope_key = ctx.umo or ctx.group_id
        policy = await asyncio.to_thread(self.library.get_policy, scope_key, ctx.persona_id)
        if not policy.allow_stickers or policy.frequency == "off":
            return ctx
        text = ctx.trigger_text.strip()
        top_k = min(max_cand, 5 if policy.frequency == "more" else (2 if policy.frequency == "less" else 3))
        if tier == "minimal":
            top_k = 1
        results = await self.library.search_stickers(
            text,
            character=policy.preferred_character,
            scope_key=scope_key,
            persona_id=ctx.persona_id,
            limit=16 if group else top_k,
            use_embeddings=(tier != "minimal" and decision_action != "acknowledge"),
        )
        if group:
            ctx.extra["_sticker_pool"] = sticker_choices.Pool(policy.preferred_character, results)
            if ctx.extra.get("defer_reply_selection"):
                return ctx
            return await self.finalize_reply_context(ctx)
        if not results:
            return ctx

        sticker_choices.inject_private(ctx, results, policy)
        return ctx

    async def finalize_reply_context(self, ctx: ReplyContext) -> ReplyContext:
        """Only local lookups after the expression plan. Never send anything from this hook."""
        pool = ctx.extra.pop("_sticker_pool", None)
        if not isinstance(pool, sticker_choices.Pool) or not sticker_intent.eligible(ctx):
            return ctx
        cfg = self._cfg()
        cap = self._preview_limit(ctx, cfg)
        if not cap:
            return ctx
        policy = await asyncio.to_thread(self.library.get_policy, ctx.umo or ctx.group_id, ctx.persona_id)
        if not policy.allow_stickers or policy.frequency == "off":
            return ctx
        choices = await asyncio.to_thread(
            sticker_choices.choose, self.library, self.feedback_store, ctx, pool, policy, cfg, cap,
        )
        self.intake.stats["candidates_offered" if choices else "candidates_empty"] += 1
        sticker_choices.inject(ctx, choices, exchange=ctx.extra.get("room_sticker_count", 0) >= 2,
                               frequency=policy.frequency)
        return ctx

    async def after_reply_draft(self, draft: ReplyDraft) -> ReplyDraft:
        """Resolve [MEME:<id>] control tag into a structured sticker attachment."""
        original_text = draft.text or ""
        offered = draft.metadata.get("visual_sticker_ids")
        aliases = draft.metadata.get("visual_sticker_aliases") if offered else None
        if offered is not None:
            original_text = _BRACKETED.sub(_clean_alias_tag, original_text)
        matches = list(_MEME_TAG_RE.finditer(original_text))

        def resolve(value):
            return aliases.get(value.lower(), "") if isinstance(aliases, dict) and aliases else value
        if offered:
            picked = any(resolve(m.group(1)) in offered for m in matches)
            self.intake.stats["candidate_selected" if picked else "candidate_not_selected"] += 1
            sticker_choices.log_selection(len(offered), picked)
        if not matches and not _ANY_MEME_TAG_RE.search(original_text):
            return draft

        cfg = self._cfg()
        scope_key = draft.umo or draft.group_id
        policy = self.library.get_policy(scope_key, draft.persona_id)
        cleaned = re.sub(r"\n{3,}", "\n\n", _ANY_MEME_TAG_RE.sub("", original_text)).strip()
        target_ok = self._send_target_allowed(cfg, draft.umo, draft.group_id)

        joint_disabled = not cfg.get("llm_joint_reply", True) or cfg.get("joint_reply_max_preview_images") == 0
        if (draft.attachments or draft.suppress or cleaned.upper() == "[SKIP]" or not cfg.get("auto_send_meme", True)
                or not target_ok or not policy.allow_stickers or policy.frequency == "off"
                or (offered is not None and joint_disabled)):
            draft.text = cleaned
            if not cleaned and not draft.attachments:
                draft.suppress = True
            return draft

        # Resolve at most one sticker per reply turn to keep replies natural
        attached = False
        for match in matches:
            sticker_id = resolve(match.group(1).strip())
            if offered is not None and sticker_id not in offered:
                continue
            entry = self.library.store.get_sticker(sticker_id)
            if (
                entry is None
                or not self._sticker_visible_in_scope(entry, scope_key)
                or (offered is not None and not sticker_choices.valid_candidate(entry, scope_key, policy.preferred_character))
                or not entry.file_path
                or not await asyncio.to_thread(Path(entry.file_path).is_file)
            ):
                continue
            draft.attachments.append(
                {
                    "type": "sticker",
                    "sticker_id": entry.sticker_id,
                    "file_path": entry.file_path,
                    "description": entry.description,
                    "overlay_text": entry.overlay_text,
                }
            )
            draft.metadata["visual_sticker_staged"] = entry.sticker_id
            self.intake.stats["sticker_attached"] += 1
            attached = True
            break
        draft.text = cleaned
        if not cleaned and not attached and not draft.attachments:
            draft.suppress = True
        return draft

    @staticmethod
    def _resolve_file_uri(raw_val: str) -> str:
        val = str(raw_val or "").strip()
        if not val.startswith("file://"):
            return val
        sp = urlsplit(val)
        path = unquote(sp.path or "")
        if sp.netloc and sp.netloc.lower() != "localhost":
            path = f"//{sp.netloc}{path}"
        if len(path) >= 3 and path[0] == "/" and path[1].isalpha() and path[2] == ":":
            path = path[1:]
        return path

    async def _load_attachment_bytes(self, item: dict[str, Any], *, proxy: str = "", max_bytes: int = MAX_IMAGE_BYTES) -> bytes | None:
        raw_b = item.get("bytes")
        if isinstance(raw_b, (bytes, bytearray, memoryview)) and raw_b:
            return bytes(raw_b)
        if str(item.get("base64") or "").strip():
            return None
        for key in ("file_path", "url"):
            val = str(item.get(key) or "").strip()
            if not val:
                continue
            if val.startswith(("http://", "https://")):
                try:
                    fetched = await fetch_safe_image_bytes(val, proxy=proxy, max_bytes=max_bytes)
                    if fetched:
                        return fetched
                except UnsafeImageURLError as exc:
                    logger.warning("Blocked unsafe image URL %s: %s", val[:80], exc)
                    continue
                except Exception as exc:
                    logger.debug("Auto-collect download failed for %s: %s", val[:80], exc)
                    continue
            else:
                def _read_local(p_str: str) -> bytes | None:
                    p = Path(p_str)
                    if not p.is_file() or p.stat().st_size > max_bytes:
                        return None
                    return p.read_bytes()

                local = await asyncio.to_thread(_read_local, self._resolve_file_uri(val))
                if local:
                    return local
        return None

    async def after_reply_sent(self, event: ReplySentEvent) -> None:
        """Capture Core Pacer `platform_msg_ids` and sticker delivery outcomes for effectiveness tracking."""
        if self.feedback_store is None:
            return
        meta = event.metadata if isinstance(event.metadata, dict) else {}
        sticker_ids: list[str] = []
        for raw_key in ("staged_sticker_ids", "sticker_ids"):
            vals = meta.get(raw_key)
            if isinstance(vals, (list, tuple)):
                for s in vals:
                    if clean := str(s or "").strip():
                        if clean not in sticker_ids:
                            sticker_ids.append(clean)
        if single := str(meta.get("visual_sticker_sent") or "").strip():
            if single not in sticker_ids:
                sticker_ids.append(single)
        if not sticker_ids:
            return

        scope_key = str(event.group_id or event.umo or "").strip()
        platform_msg_ids = receipt_ids(meta.get("platform_msg_ids"))
        cancelled = bool(meta.get("barge_in_cancelled") or meta.get("cancelled"))
        delivery_status = "cancelled" if cancelled else meta.get("delivery_status")
        outcomes_map = meta.get("sticker_outcomes") if isinstance(meta.get("sticker_outcomes"), dict) else {}

        attachments = meta.get("attachments")
        if not isinstance(attachments, (list, tuple)):
            attachments = ()
        for sid in sticker_ids:
            own = [a for a in attachments if isinstance(a, dict) and str(a.get("sticker_id") or "").strip() == sid]
            # A text-only legacy receipt cannot confirm an attachment. Ambiguous IDs
            # shared by sibling attachments cannot identify a delivered sticker.
            other = set(receipt_ids(*(a.get("platform_msg_ids") for a in attachments
                                      if isinstance(a, dict) and a not in own)))
            receipts = [mid for mid in receipt_ids(*(a.get("platform_msg_ids") for a in own))
                        if mid not in other and (not platform_msg_ids or mid in platform_msg_ids)]
            per_out = outcomes_map.get(sid) if isinstance(outcomes_map.get(sid), dict) else {}
            status, receipts = normalize_delivery(receipts, delivery_status, per_out.get("status"),
                                                   *(a.get("delivery_status") or a.get("status") for a in own))
            # A non-quoted follow-up can only refer unambiguously to a sticker-only reply.
            anchor = str(meta.get("bot_msg_id") or "").strip() if (
                len(sticker_ids) == 1 and receipts and len(attachments) == 1 and own
                and not any(s.strip() for s in event.segments) and set(receipts) == set(platform_msg_ids)
            ) else ""
            default_label = "barge_in_cancelled" if cancelled else status
            label = str(per_out.get("label") or per_out.get("outcome") or meta.get("sticker_outcome") or "").strip()
            if not label or label.lower() in {"sent", "delivered", "confirmed"}:
                label = "delivered" if status == "sent" else default_label
            default_score = float(meta.get("reaction_score") or (-0.5 if cancelled else 0.0))
            score = float(per_out.get("score", default_score))
            mode = "core_pacer" if sid in (meta.get("staged_sticker_ids") or ()) else "meme_tag"
            outcome = "confirmed" if status == "sent" else status
            details = dict(
                umo=event.umo,
                persona_id=event.persona_id,
                platform_msg_ids=receipts,
                delivery_mode=mode,
                delivery_status=status,
                reaction_score=score,
                outcome_label=label,
                outcome_meta={**{k: v for k, v in per_out.items() if k not in {"label", "outcome", "score", "status"}},
                              "sole_sticker_turn": anchor},
                now=event.timestamp,
            )

            def persist(sid=sid, details=details, status=status):
                self.feedback_store.record_delivery(scope_key, sid, **details)
                if status == "sent" and callable(getattr(self.library, "record_sent", None)):
                    self.library.record_sent(sid, scope_key=event.umo or scope_key)

            if status == "sent" and isinstance(self.feedback_store, StickerFeedbackStore):
                if not self.feedback_store.confirm_once(event.umo, receipts, persist):
                    continue
            else:
                persist()
            self.intake.stats["delivery_" + outcome] += 1
            logger.info("Sticker delivery outcome=%s", outcome)

    def _track_turn_sticker_reaction(self, event: TurnEvent, scope_key: str) -> None:
        if self.feedback_store is None or event.is_bot:
            return
        meta = event.metadata if isinstance(event.metadata, dict) else {}
        target = meta.get("feedback_target")
        ref = str(meta.get("reply_to_id") or "").strip()
        anchor = ""
        if not event.umo or ("feedback_target" in meta and not isinstance(target, dict)):
            return
        if isinstance(target, dict):
            kind = target.get("kind")
            message = str(target.get("message_id") or "")
            if kind == "target" and not ref and message:
                anchor = message
            elif kind != "exact" or not ref or message != ref:
                return
        explicit = meta.get("sticker_reaction") or meta.get("sticker_outcome")
        if isinstance(explicit, dict):
            supplied = str(explicit.get("reply_to_id") or "").strip()
            if supplied and ref and supplied != ref:
                return
            self.feedback_store.record_reaction_feedback(
                scope_key, umo=event.umo, persona_id=event.persona_id, bot_msg_id=anchor,
                reaction_id=event.message_id, strict_persona=isinstance(target, dict),
                sticker_id=str(explicit.get("sticker_id") or ""), reply_to_msg_id=supplied or ref,
                reaction_score=float(explicit.get("score") or 0.0),
                outcome_label=str(explicit.get("label") or explicit.get("outcome") or "explicit_feedback"),
                outcome_meta={"sender_id": event.sender_id}, now=event.timestamp,
            )
            return
        if not ref and not anchor:
            return
        reply_to_id = ref
        text = str(event.text or "").strip()
        has_images = isinstance(meta.get("image_attachments"), list) and bool(meta.get("image_attachments"))
        score, label = 0.0, ""
        if _NEG_REACTION_RE.search(text):
            score, label = -1.0, "negative_reaction"
        elif _POS_REACTION_RE.search(text):
            score, label = 1.0, "positive_reaction"
        elif reply_to_id and has_images:
            score, label = 0.75, "sticker_reply_back"
        elif reply_to_id:
            score, label = 0.4, "replied_to_sticker"
        if score != 0.0:
            self.feedback_store.record_reaction_feedback(
                scope_key, umo=event.umo, persona_id=event.persona_id, bot_msg_id=anchor,
                reaction_id=event.message_id, strict_persona=isinstance(target, dict),
                reply_to_msg_id=reply_to_id,
                reaction_score=score,
                outcome_label=label,
                outcome_meta={"sender_id": event.sender_id},
                now=event.timestamp,
            )

    async def wait_pending_auto_collect(self, timeout: float = 5.0) -> None:
        """Await any in-flight background auto-collect jobs (for graceful shutdown / tests)."""
        events = list(self._bg_collect_events)
        if events:
            await asyncio.wait_for(asyncio.gather(*(e.wait() for e in events), return_exceptions=True), timeout=timeout)
        tasks = [t for t in self._bg_collect_tasks if not t.done()]
        if tasks:
            await asyncio.wait_for(asyncio.gather(*tasks, return_exceptions=True), timeout=timeout)

    async def on_turn_ingested(self, event: TurnEvent) -> None:
        """Track human sticker reaction feedback and asynchronously collect inbound image stickers."""
        if event.is_bot or self.handle.disposed:
            return
        from chat_dynamics.sdk.member_preferences import get_preferences
        if not get_preferences(event.umo, event.sender_id, hub=getattr(self.handle, "hub", None))["remember"]:
            return
        scope_key = event.group_id or event.umo
        self._track_turn_sticker_reaction(event, scope_key)
        attachments = event.metadata.get("image_attachments")
        if not isinstance(attachments, list) or not attachments:
            return
        if self._cfg().get("sticker_intake") == "persona_qq":
            self.intake.submit(event, attachments)
            return
        await self._legacy_collect(event, event.umo or event.group_id, attachments)

    # ── LLM Tool Wrappers ─────────────────────────────────────────────────

    async def tool_search_stickers(self, query: str, *, character: str = "", limit: int = 5, scope_key: str = "") -> dict[str, Any]:
        """Search sticker library using hybrid lexical + embedding matching."""
        results = await self.library.search_stickers(query, character=character, scope_key=scope_key, limit=max(1, min(int(limit), 12)))
        return {
            "query": query,
            "count": len(results),
            "items": [
                {
                    "sticker_id": r.sticker.sticker_id, "category": r.sticker.category,
                    "description": r.sticker.description, "overlay_text": r.sticker.overlay_text,
                    "tags": r.sticker.tags, "character": r.sticker.character, "score": round(r.score, 4),
                }
                for r in results
            ],
        }

    async def tool_send_sticker(self, sticker_id: str, *, scope_key: str = "", persona_id: str = "") -> dict[str, Any]:
        """Resolve a candidate. Its attachment owns the eventual platform receipt."""
        cfg = self._cfg()
        if not bool(cfg.get("auto_send_meme", True)):
            return {"ok": False, "error": "stickers_disabled_by_config"}
        if scope_key:
            if not self._send_target_allowed(cfg, scope_key):
                return {"ok": False, "error": "stickers_blocked_by_target_filter"}
            policy = self.library.get_policy(scope_key, persona_id)
            if not policy.allow_stickers or policy.frequency == "off":
                return {"ok": False, "error": "stickers_disabled_by_policy"}
        entry = self.library.store.get_sticker(sticker_id)
        if entry is None:
            return {"ok": False, "error": f"sticker_not_found:{sticker_id}"}
        if not self._sticker_visible_in_scope(entry, scope_key):
            return {"ok": False, "error": f"sticker_not_accessible:{sticker_id}"}
        if not entry.file_path or not await asyncio.to_thread(Path(entry.file_path).is_file):
            return {"ok": False, "error": f"sticker_file_missing:{sticker_id}"}
        return {
            "ok": True, "sticker_id": entry.sticker_id, "file_path": entry.file_path,
            "category": entry.category, "description": entry.description,
        }

    async def tool_generate_image(
        self, prompt: str, *, character_key: str = "", template_id: str = "", aspect_ratio: str = "",
        resolution: str = "", reference_ids: list[str] | None = None, scope_key: str = "",
        persona_id: str = "", requester_user: str = "",
    ) -> dict[str, Any]:
        """Generate an image via the active ``visual.image_backend`` slot."""
        if scope_key and not self.library.get_policy(scope_key, persona_id).allow_generation:
            return {"ok": False, "error": "generation_disabled_by_policy"}
        try:
            job = await self.generation.submit_job(
                prompt=prompt, mode="generate", character_key=character_key, template_id=template_id,
                reference_ids=reference_ids, aspect_ratio=aspect_ratio, resolution=resolution,
                requester_scope=scope_key, requester_user=requester_user, persona_id=persona_id,
            )
        except (PermissionError, KeyError, ValueError) as exc:
            return {"ok": False, "error": format_deny_reason(str(exc))}
        return {"ok": job.status == "completed", "job": job.to_dict()}

    async def tool_edit_image(
        self, prompt: str, *, reference_ids: list[str] | None = None, character_key: str = "",
        aspect_ratio: str = "1:1", resolution: str = "1K", scope_key: str = "",
        persona_id: str = "", requester_user: str = "",
    ) -> dict[str, Any]:
        """Edit one or more library reference images via ``visual.image_backend``."""
        if not reference_ids and not character_key:
            return {"ok": False, "error": "edit_requires_reference_or_character", "message": EDIT_GUIDANCE}
        if scope_key and not self.library.get_policy(scope_key, persona_id).allow_generation:
            return {"ok": False, "error": "generation_disabled_by_policy"}
        try:
            job = await self.generation.submit_job(
                prompt=prompt, mode="edit", character_key=character_key, reference_ids=reference_ids,
                aspect_ratio=aspect_ratio, resolution=resolution, requester_scope=scope_key, requester_user=requester_user,
                persona_id=persona_id,
            )
        except (PermissionError, KeyError, ValueError) as exc:
            if str(exc).startswith("Character reference sticker not found:"):
                return {"ok": False, "error": "edit_reference_unavailable", "message": EDIT_GUIDANCE}
            return {"ok": False, "error": format_deny_reason(str(exc))}
        return {"ok": job.status == "completed", "job": job.to_dict()}

    async def tool_list_characters(self) -> dict[str, Any]:
        """List saved character profiles and appearance cues for image generation."""
        chars = self.generation.list_characters()
        return {
            "count": len(chars),
            "items": [
                {"key": c.key, "name": c.name, "appearance": c.appearance[:200], "style": c.style[:120], "reference_count": len(c.references)}
                for c in chars
            ],
        }

    async def tool_list_templates(self, *, category: str = "") -> dict[str, Any]:
        """List available image generation prompt templates."""
        tpls = self.generation.templates.list_templates(category=category) if self.generation.templates else []
        return {
            "count": len(tpls),
            "items": [
                {"template_id": t["template_id"], "name": t["name"], "category": t["category"], "aspect_ratio": t["aspect_ratio"], "resolution": t["resolution"]}
                for t in tpls
            ],
        }

    def tool_definitions(self) -> list[dict[str, Any]]:
        """Return compact JSON-schema metadata for AstrBot LLM tool registration."""
        return [
            {"name": "visual_search_stickers", "description": "按情绪、图上文字、标签或角色检索表情包图库。", "handler": self.tool_search_stickers},
            {"name": "visual_send_sticker", "description": "按 visual_search_stickers 返回的 sticker_id 发送表情包。", "handler": self.tool_send_sticker},
            {"name": "visual_generate_image", "description": "根据提示词和可选角色参考形象或提示词模板生成图片。", "handler": self.tool_generate_image},
            {"name": "visual_edit_image", "description": EDIT_GUIDANCE, "handler": self.tool_edit_image},
            {"name": "visual_list_characters", "description": "查询已保存的角色档案与参考形象列表。", "handler": self.tool_list_characters},
            {"name": "visual_list_templates", "description": "查询可用的图像生成提示词模板列表。", "handler": self.tool_list_templates},
        ]
