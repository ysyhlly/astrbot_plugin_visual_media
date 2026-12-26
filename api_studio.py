"""Character references, image generation/edit jobs, policies, and config REST routes."""

from __future__ import annotations

import asyncio
import base64
from collections.abc import Callable
from pathlib import Path
from typing import Any

from chat_dynamics.sdk import ExtensionHandle

from .defaults import API_PREFIX, build_visual_config_payload
from .services import (
    VISUAL_COMMANDS_MANIFEST,
    GenerationService,
    PromptTemplateService,
    QuotaLimitService,
    StickerLibraryService,
)
from .services.sticker_utils import sniff_image_mime
from .services.templates_limits import format_deny_reason
from .store import VisualStore


class _QuotaDeniedError(ValueError, PermissionError):
    """Maps quota/policy denials to HTTP 400 in dispatch_http while remaining a PermissionError."""


def _merge(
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


def register_studio_routes(
    handle: ExtensionHandle,
    *,
    store: VisualStore,
    library: StickerLibraryService,
    generation: GenerationService,
    templates: PromptTemplateService | None = None,
    limits: QuotaLimitService | None = None,
    get_config: Callable[[], dict[str, Any]] | None = None,
    update_config: Callable[[dict[str, Any]], dict[str, Any]] | None = None,
) -> None:
    """Register characters, generation studio jobs, preferences, and config REST routes."""

    def _enrich_character(profile_dict: dict[str, Any]) -> dict[str, Any]:
        ref_summaries: list[dict[str, Any]] = []
        for ref_id in profile_dict.get("references") or []:
            stk = store.get_sticker(ref_id) or store.get_sticker_by_sha256(ref_id)
            if stk is not None:
                ref_summaries.append(
                    {
                        "sticker_id": stk.sticker_id,
                        "description": stk.description,
                        "overlay_text": stk.overlay_text,
                        "category": stk.category,
                        "scope_mode": stk.scope_mode,
                        "width": stk.width,
                        "height": stk.height,
                    }
                )
        return {**profile_dict, "reference_stickers": ref_summaries}

    async def list_characters(
        query: dict[str, Any] | None = None,
        body: dict[str, Any] | None = None,
        **kwargs: Any,
    ) -> dict[str, Any]:
        _ = _merge(query, body, kwargs)
        chars = [_enrich_character(c.to_dict()) for c in generation.list_characters()]
        return {"status": "ok", "count": len(chars), "items": chars}

    async def upsert_character(
        query: dict[str, Any] | None = None,
        body: dict[str, Any] | None = None,
        **kwargs: Any,
    ) -> dict[str, Any]:
        p = _merge(query, body, kwargs)
        profile = await generation.save_character(p)
        return {"status": "ok", "character": _enrich_character(profile.to_dict())}

    async def delete_character(
        query: dict[str, Any] | None = None,
        body: dict[str, Any] | None = None,
        **kwargs: Any,
    ) -> dict[str, Any]:
        p = _merge(query, body, kwargs)
        key = str(p.get("key") or "").strip()
        if not key:
            raise ValueError("key is required.")
        restore = _as_bool(p.get("restore_references"), True)
        return {"status": "ok", "deleted": generation.delete_character(key, restore_references=restore), "key": key}

    async def mutate_character_refs(
        query: dict[str, Any] | None = None,
        body: dict[str, Any] | None = None,
        **kwargs: Any,
    ) -> dict[str, Any]:
        p = _merge(query, body, kwargs)
        key = str(p.get("key") or "").strip()
        action = str(p.get("action") or "").strip()
        sticker_ids = p.get("sticker_ids")
        if not key or not isinstance(sticker_ids, list):
            raise ValueError("key and sticker_ids list are required.")
        iso = p.get("isolate_references")
        profile = await generation.update_character_references(
            key,
            action=action,
            sticker_ids=sticker_ids,
            isolate_references=None if iso is None else _as_bool(iso),
        )
        return {"status": "ok", "character": _enrich_character(profile.to_dict())}

    async def check_character_consistency(
        query: dict[str, Any] | None = None,
        body: dict[str, Any] | None = None,
        **kwargs: Any,
    ) -> dict[str, Any]:
        p = _merge(query, body, kwargs)
        key = str(p.get("key") or "").strip()
        if not key:
            raise ValueError("key is required.")
        result = await generation.test_character_check(
            key,
            job_id=str(p.get("job_id") or "").strip(),
            sticker_id=str(p.get("sticker_id") or "").strip(),
            image_base64=str(p.get("image_base64") or ""),
            prompt=str(p.get("prompt") or ""),
        )
        return {"status": "ok", "key": key, "check_result": result}

    async def list_jobs(
        query: dict[str, Any] | None = None,
        body: dict[str, Any] | None = None,
        **kwargs: Any,
    ) -> dict[str, Any]:
        p = _merge(query, body, kwargs)
        page = store.list_jobs(
            status=str(p.get("status") or "").strip(),
            character_key=str(p.get("character_key") or "").strip(),
            limit=_as_int(p.get("limit"), 30),
            offset=_as_int(p.get("offset"), 0),
        )
        return {"status": "ok", **page}

    async def submit_generation(
        query: dict[str, Any] | None = None,
        body: dict[str, Any] | None = None,
        **kwargs: Any,
    ) -> dict[str, Any]:
        p = _merge(query, body, kwargs)
        if p.get("reference_paths"):
            raise ValueError("REST API does not accept raw reference_paths; use reference_ids or character_key.")
        run_check = p.get("run_character_check")
        try:
            scope = str(p.get("requester_scope") or "")
            if scope and not library.get_policy(scope, str(p.get("persona_id") or "")).allow_generation:
                raise PermissionError("generation_disabled_by_policy")
            job = await generation.submit_job(
                prompt=str(p.get("prompt") or ""),
                mode=str(p.get("mode") or "generate"),
                character_key=str(p.get("character_key") or "").strip(),
                template_id=str(p.get("template_id") or "").strip(),
                reference_ids=p.get("reference_ids"),
                aspect_ratio=str(p.get("aspect_ratio") or ""),
                resolution=str(p.get("resolution") or ""),
                provider=str(p.get("provider") or ""),
                model=str(p.get("model") or ""),
                requester_scope=scope,
                requester_user=str(p.get("requester_user") or ""),
                persona_id=str(p.get("persona_id") or ""),
                background=_as_bool(p.get("background"), False),
                run_character_check=None if run_check is None else _as_bool(run_check),
                options=p.get("options") if isinstance(p.get("options"), dict) else None,
            )
        except PermissionError as exc:
            raw = str(exc)
            raise _QuotaDeniedError(f"{format_deny_reason(raw)} ({raw})") from exc
        return {"status": "ok", "job": job.to_dict()}

    async def get_job_preview(
        query: dict[str, Any] | None = None,
        body: dict[str, Any] | None = None,
        **kwargs: Any,
    ) -> dict[str, Any]:
        p = _merge(query, body, kwargs)
        job_id = str(p.get("job_id") or "").strip()
        index = max(0, _as_int(p.get("index"), 0))
        job = generation.get_job(job_id)
        if job is None:
            raise KeyError(f"Generation job not found: {job_id}")
        if not job.output_paths or index >= len(job.output_paths):
            raise KeyError(f"Job output image not found: {job_id}#{index}")

        def _read_output() -> tuple[bytes, str]:
            path = Path(job.output_paths[index]).resolve()
            if not path.is_relative_to(library.data_dir.resolve()):
                raise ValueError("Job output path outside plugin data directory.")
            if not path.is_file():
                raise KeyError(f"Output image file missing: {job_id}#{index}")
            data = path.read_bytes()
            return data, sniff_image_mime(data, path.suffix.lstrip("."))

        raw, mime_type = await asyncio.to_thread(_read_output)
        return {
            "status": "ok",
            "job_id": job_id,
            "index": index,
            "total_outputs": len(job.output_paths),
            "mime_type": mime_type,
            "data_base64": base64.b64encode(raw).decode("ascii"),
        }

    async def retry_job(
        query: dict[str, Any] | None = None,
        body: dict[str, Any] | None = None,
        **kwargs: Any,
    ) -> dict[str, Any]:
        p = _merge(query, body, kwargs)
        job_id = str(p.get("job_id") or "").strip()
        if not job_id:
            raise ValueError("job_id is required.")
        try:
            job = await generation.retry_job(job_id, background=_as_bool(p.get("background"), False))
        except PermissionError as exc:
            raw = str(exc)
            raise _QuotaDeniedError(f"{format_deny_reason(raw)} ({raw})") from exc
        return {"status": "ok", "job": job.to_dict()}

    async def delete_job(
        query: dict[str, Any] | None = None,
        body: dict[str, Any] | None = None,
        **kwargs: Any,
    ) -> dict[str, Any]:
        p = _merge(query, body, kwargs)
        job_id = str(p.get("job_id") or "").strip()
        if not job_id:
            raise ValueError("job_id is required.")
        deleted = generation.delete_job(job_id, remove_files=_as_bool(p.get("remove_files"), False))
        return {"status": "ok", "deleted": deleted, "job_id": job_id}

    async def save_job_to_library(
        query: dict[str, Any] | None = None,
        body: dict[str, Any] | None = None,
        **kwargs: Any,
    ) -> dict[str, Any]:
        p = _merge(query, body, kwargs)
        job_id = str(p.get("job_id") or "").strip()
        index = max(0, _as_int(p.get("index"), 0))
        job = generation.get_job(job_id)
        if job is None:
            raise KeyError(f"Generation job not found: {job_id}")
        if not job.output_paths or index >= len(job.output_paths):
            raise KeyError(f"Job output image not found: {job_id}#{index}")
        entry, created = await library.collect_sticker(
            file_path=job.output_paths[index],
            category=str(p.get("category") or "general"),
            description=str(p.get("description") or job.prompt[:120]),
            overlay_text=str(p.get("overlay_text") or ""),
            tags=p.get("tags"),
            character=str(p.get("character") or job.character_key),
            scope_mode=str(p.get("scope_mode") or "public"),
            promote_pending=False,
            allow_visual_dup=_as_bool(p.get("allow_visual_dup"), True),
        )
        return {"status": "ok", "created": created, "sticker": entry.to_dict()}

    async def get_preferences(
        query: dict[str, Any] | None = None,
        body: dict[str, Any] | None = None,
        **kwargs: Any,
    ) -> dict[str, Any]:
        p = _merge(query, body, kwargs)
        scope_key = str(p.get("scope_key") or "").strip()
        persona_id = str(p.get("persona_id") or "").strip()
        if scope_key:
            pref = library.get_policy(scope_key, persona_id)
            return {"status": "ok", "preference": pref.to_dict()}
        prefs = [item.to_dict() for item in store.list_preferences()]
        return {"status": "ok", "count": len(prefs), "items": prefs}

    async def upsert_preference(
        query: dict[str, Any] | None = None,
        body: dict[str, Any] | None = None,
        **kwargs: Any,
    ) -> dict[str, Any]:
        p = _merge(query, body, kwargs)
        pref = library.set_policy(
            scope_key=str(p.get("scope_key") or ""),
            persona_id=str(p.get("persona_id") or ""),
            frequency=str(p.get("frequency") or "auto"),
            allow_stickers=_as_bool(p.get("allow_stickers"), True),
            allow_generation=_as_bool(p.get("allow_generation"), True),
            auto_collect=_as_bool(p.get("auto_collect"), False),
            cooldown_seconds=_as_float(p.get("cooldown_seconds"), 120.0),
            preferred_character=str(p.get("preferred_character") or ""),
        )
        return {"status": "ok", "preference": pref.to_dict()}

    async def delete_preference(
        query: dict[str, Any] | None = None,
        body: dict[str, Any] | None = None,
        **kwargs: Any,
    ) -> dict[str, Any]:
        p = _merge(query, body, kwargs)
        scope_key = str(p.get("scope_key") or "").strip()
        persona_id = str(p.get("persona_id") or "").strip()
        if not scope_key:
            raise ValueError("scope_key is required.")
        deleted = store.delete_preference(scope_key, persona_id)
        return {"status": "ok", "deleted": deleted, "scope_key": scope_key, "persona_id": persona_id}

    async def get_visual_config(
        query: dict[str, Any] | None = None,
        body: dict[str, Any] | None = None,
        **kwargs: Any,
    ) -> dict[str, Any]:
        _ = _merge(query, body, kwargs)
        payload = get_config() if callable(get_config) else build_visual_config_payload({})
        return {"status": "ok", **payload}

    async def post_visual_config(
        query: dict[str, Any] | None = None,
        body: dict[str, Any] | None = None,
        **kwargs: Any,
    ) -> dict[str, Any]:
        p = _merge(query, body, kwargs)
        if not callable(update_config):
            raise RuntimeError("Visual config editor is unavailable.")
        payload = update_config(p)
        return {"status": "ok", **payload}

    async def get_templates(
        query: dict[str, Any] | None = None,
        body: dict[str, Any] | None = None,
        **kwargs: Any,
    ) -> dict[str, Any]:
        p = _merge(query, body, kwargs)
        items = (
            templates.list_templates(
                category=str(p.get("category") or "").strip(),
                keyword=str(p.get("q") or "").strip(),
            )
            if templates is not None
            else []
        )
        return {"status": "ok", "count": len(items), "items": items}

    async def post_templates(
        query: dict[str, Any] | None = None,
        body: dict[str, Any] | None = None,
        **kwargs: Any,
    ) -> dict[str, Any]:
        if templates is None:
            raise RuntimeError("PromptTemplateService is unavailable.")
        p = _merge(query, body, kwargs)
        action = str(p.get("action") or "upsert").strip()
        if action == "delete":
            tid = str(p.get("template_id") or "").strip()
            if not tid:
                raise ValueError("template_id is required.")
            return {"status": "ok", "deleted": templates.delete_template(tid), "template_id": tid}
        if action == "render":
            tid = str(p.get("template_id") or "").strip()
            rendered = templates.render(tid, str(p.get("user_prompt") or p.get("prompt") or ""))
            return {"status": "ok", "rendered": rendered}
        tpl = templates.upsert_template(p)
        return {"status": "ok", "template": tpl}

    async def get_limits(
        query: dict[str, Any] | None = None,
        body: dict[str, Any] | None = None,
        **kwargs: Any,
    ) -> dict[str, Any]:
        _ = _merge(query, body, kwargs)
        state = limits.list_state() if limits is not None else {"rules": [], "usage": {}}
        return {"status": "ok", **state}

    async def post_limits(
        query: dict[str, Any] | None = None,
        body: dict[str, Any] | None = None,
        **kwargs: Any,
    ) -> dict[str, Any]:
        if limits is None:
            raise RuntimeError("QuotaLimitService is unavailable.")
        p = _merge(query, body, kwargs)
        action = str(p.get("action") or "upsert_rule").strip()
        if action == "delete_rule":
            rid = str(p.get("rule_id") or "").strip()
            if not rid:
                raise ValueError("rule_id is required.")
            return {"status": "ok", "deleted": limits.delete_rule(rid), "rule_id": rid, **limits.list_state()}
        if action == "reset_usage":
            cleared = limits.reset_usage(scope_id=str(p.get("scope_id") or "").strip())
            return {"status": "ok", "cleared": cleared, **limits.list_state()}
        if action == "update_policy":
            if not callable(update_config):
                raise RuntimeError("Visual config editor is unavailable.")
            patch: dict[str, Any] = {}
            if "group_limit_mode" in p:
                patch["group_limit_mode"] = p["group_limit_mode"]
            if "group_limit_list" in p:
                patch["group_limit_list"] = p["group_limit_list"]
            if isinstance(p.get("global_rate_limit"), dict):
                gr = p["global_rate_limit"]
                for k in ("enabled", "period_seconds", "max_requests"):
                    if k in gr:
                        patch[f"global_rate_limit_{k}"] = gr[k]
            if isinstance(p.get("default_rate_limit"), dict):
                dr = p["default_rate_limit"]
                for k in ("enabled", "period_seconds", "max_requests"):
                    if k in dr:
                        patch[f"default_rate_limit_{k}"] = dr[k]
            update_config(patch)
            return {"status": "ok", **limits.list_state()}
        rule = limits.upsert_rule(p)
        return {"status": "ok", "rule": rule, **limits.list_state()}

    async def get_commands(
        query: dict[str, Any] | None = None,
        body: dict[str, Any] | None = None,
        **kwargs: Any,
    ) -> dict[str, Any]:
        _ = _merge(query, body, kwargs)
        return {
            "status": "ok",
            "commands": list(VISUAL_COMMANDS_MANIFEST),
            "llm_tools": [
                {"name": name, "description": desc}
                for name, desc in (
                    ("visual_search_stickers", "按情绪、图上文字、标签或角色检索表情包图库"),
                    ("visual_send_sticker", "按 sticker_id 发送图库表情包"),
                    ("visual_generate_image", "根据提示词/角色参考/模板生成图片"),
                    ("visual_edit_image", "仅编辑图库参考图或角色，聊天图片请附带或引用原图并发送 /改图 <修改要求>"),
                    ("visual_list_characters", "查询已保存的角色参考档案列表"),
                    ("visual_list_templates", "查询可用的图像生成提示词模板"),
                )
            ],
        }

    routes = [
        ("GET", f"{API_PREFIX}/characters", list_characters, "查询角色参考形象列表（含参考图摘要）"),
        ("POST", f"{API_PREFIX}/characters", upsert_character, "创建或更新角色参考形象"),
        ("POST", f"{API_PREFIX}/characters/delete", delete_character, "删除角色参考形象"),
        ("POST", f"{API_PREFIX}/characters/references", mutate_character_refs, "绑定或解绑角色参考图"),
        ("POST", f"{API_PREFIX}/characters/check", check_character_consistency, "运行角色参考形象一致性核对测试"),
        ("GET", f"{API_PREFIX}/jobs", list_jobs, "查询生图与改图任务列表"),
        ("POST", f"{API_PREFIX}/generate", submit_generation, "提交多模态生图或改图任务"),
        ("GET", f"{API_PREFIX}/jobs/preview", get_job_preview, "获取生图任务产出图 Base64 预览"),
        ("POST", f"{API_PREFIX}/jobs/retry", retry_job, "重试指定生图/改图任务"),
        ("POST", f"{API_PREFIX}/jobs/delete", delete_job, "删除指定生图任务记录"),
        ("POST", f"{API_PREFIX}/jobs/save", save_job_to_library, "将生图产出收藏入表情包图库"),
        ("GET", f"{API_PREFIX}/templates", get_templates, "查询提示词模板库"),
        ("POST", f"{API_PREFIX}/templates", post_templates, "创建、编辑、渲染或删除提示词模板"),
        ("GET", f"{API_PREFIX}/limits", get_limits, "查询生图配额规则、限流策略与今日用量"),
        ("POST", f"{API_PREFIX}/limits", post_limits, "更新生图限流策略、规则或重置用量统计"),
        ("GET", f"{API_PREFIX}/commands", get_commands, "查询群间视觉已注册聊天指令与 LLM 工具"),
        ("GET", f"{API_PREFIX}/preferences", get_preferences, "查询群聊/人设媒体偏好策略"),
        ("POST", f"{API_PREFIX}/preferences", upsert_preference, "更新群聊/人设媒体偏好策略"),
        ("POST", f"{API_PREFIX}/preferences/delete", delete_preference, "重置或删除群聊/人设媒体偏好策略"),
        ("GET", f"{API_PREFIX}/config", get_visual_config, "获取视觉工坊运行配置与可选项"),
        ("POST", f"{API_PREFIX}/config", post_visual_config, "更新视觉工坊运行配置"),
    ]
    for method, path, fn, summary in routes:
        handle.register_api(method, path, fn, summary=summary)
