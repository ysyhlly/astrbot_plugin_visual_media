"""Select image references and retain replayable, non-secret inputs for generation jobs."""

from __future__ import annotations

import hashlib
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any

from chat_dynamics.sdk import BUILTIN_PROVIDER_ID

from ..defaults import MAX_CHARACTER_REFS, REFERENCE_LIMITS
from ..models import CharacterProfile, ImageGenRequest, ImageJob
from .character_references import canonical

if TYPE_CHECKING:
    from .generation_service import GenerationService

# Only persist generation parameters. Arbitrary provider options may contain credentials or media.
_REPLAY_OPTIONS = frozenset({
    "async_mode", "function", "n", "negative_prompt", "prompt_extend", "quality",
    "response_format", "watermark", "seed", "style", "strength", "steps", "guidance_scale",
})
EXPIRED_EDIT = "临时原图已清理，无法重试。请重新附带原图并发送 /改图 <修改指令>。"


@dataclass(slots=True)
class References:
    paths: list[str]
    source_ids: list[str]
    character_start: int


def collect_references(
    service: GenerationService,
    profile: CharacterProfile | None,
    reference_ids: list[str] | None,
    reference_paths: list[str] | None,
    provider: str = "",
) -> References:
    """Reserve space for every distinct explicit input before filling with optional character views."""
    limit = REFERENCE_LIMITS.get(provider, MAX_CHARACTER_REFS)
    selected: dict[Path, str] = {}
    for ref_id in reference_ids or ():
        selected.setdefault(service.resolve_reference_path(ref_id), ref_id)
    for path in reference_paths or ():
        selected.setdefault(service._validate_allowed_path(path), "")
    if len(selected) > limit:
        raise ValueError(f"指定的输入图超过当前后端上限（{limit} 张），请减少图片后再试。")
    explicit_count = len(selected)
    if profile:
        for ref_id in profile.references:
            if len(selected) == limit:
                break
            try:
                selected.setdefault(service.resolve_reference_path(ref_id), ref_id)
            except (ValueError, PermissionError):
                continue
    return References([str(p) for p in selected], list(selected.values()), explicit_count)


def backend_identity(service: GenerationService) -> str:
    """Compare the configured destination without retaining credentials or endpoint URLs."""
    backend = service.backend
    identity = f"{backend.provider}\n{getattr(backend, 'api_base', '').rstrip('/')}"
    return hashlib.sha256(identity.encode()).hexdigest()


def check_outputs(service: GenerationService, job: ImageJob) -> list[str]:
    """An echoed input or temporary command upload is not a generated output."""
    sources = {Path(raw) for raw in job.reference_paths}
    outputs = []
    for raw in job.output_paths:
        path = service._validate_allowed_path(raw)
        if path in sources or path.name.startswith(".edit_in_"):
            raise ValueError("不能使用改图输入代替生成结果。")
        outputs.append(str(path))
    return outputs


def recent_edit(service: GenerationService, scope: str, user: str) -> tuple[str, str]:
    """Pick one completed job before checking files. Never fall back on a missing target."""
    if not scope.strip() or not user.strip():
        return "", ""
    saved = None
    if service._cfg().get("history_enabled", True):
        row = service.store.fetchone(
            "SELECT job_id FROM generation_jobs WHERE status='completed' AND requester_scope=? AND requester_user=? "
            "ORDER BY updated_at DESC,created_at DESC,rowid DESC LIMIT 1", (scope, user)
        )
        if row:
            saved = service.store.get_job(row["job_id"])
    latest = saved
    for job in service._recent_jobs.copy().values():
        if (job.status == "completed" and job.requester_scope == scope and job.requester_user == user
                and (latest is None or (job.updated_at, job.created_at) >= (latest.updated_at, latest.created_at))):
            latest = job
    if not latest or latest.requester_scope != scope or latest.requester_user != user or latest.status != "completed":
        return "", ""
    try:
        paths = check_outputs(service, latest)
        if not paths or not Path(paths[0]).is_relative_to(service.output_dir):
            return "", ""
    except (OSError, TypeError, ValueError, RuntimeError):
        return "", ""
    return paths[0], ("历史" if latest is saved else "临时") + "任务 " + latest.job_id


def current_check_images(service: GenerationService, job: ImageJob) -> tuple[list[str], list[str]]:
    """Revalidate the character binding and gallery visibility after the backend returns."""
    current = service.get_character(job.character_key)
    references = job.character_references
    if not current or not references:
        return [], []
    allowed = set(collect_references(service, current, None, None).paths)
    if not allowed.issuperset(references):
        raise ValueError("角色参考图已变化。")
    return check_outputs(service, job), references


def snapshot(
    req: ImageGenRequest, refs: References, profile: CharacterProfile | None, *,
    slot: str, run_check: bool | None, persona_id: str, destination: str,
) -> dict[str, Any]:
    """Persist the rendered prompt once, independent of later template edits and in-memory caches."""
    data: dict[str, Any] = {"character_start": refs.character_start, "run_check": run_check}
    if any(Path(raw).name.startswith(".edit_in_") for raw in refs.paths):
        return {**data, "unavailable": EXPIRED_EDIT}
    if any(k not in _REPLAY_OPTIONS or not isinstance(v, (bool, int, float, str, type(None)))
           for k, v in req.options.items()):
        return {**data, "unavailable": "此任务包含无法安全保留的扩展参数，请重新提交。"}
    return {
        **data, "prompt": req.prompt, "provider": req.provider, "model": req.model,
        "source_ids": refs.source_ids, "options": dict(req.options),
        "slot": slot, "persona_id": persona_id, "destination": destination,
        "character_name": profile.name if profile else "", "appearance": profile.appearance if profile else "",
    }


def restore_inputs(service: GenerationService, job: ImageJob) -> tuple[ImageGenRequest, CharacterProfile | None]:
    """Recover a frozen request, rechecking authorization and file existence before reserving quota."""
    if job.retry_reason:
        raise ValueError(job.retry_reason)
    data = job.retry_snapshot
    assert data is not None
    if (data["slot"] != service.handle.slots.get_active("visual.image_backend")
            or (data["slot"] == BUILTIN_PROVIDER_ID and data["destination"] != backend_identity(service))):
        raise ValueError("原任务的生图后端已切换，请核对后重新提交。")
    if job.requester_scope and not service.library.get_policy(job.requester_scope, data["persona_id"]).allow_generation:
        raise PermissionError("generation_disabled_by_policy")
    profile = service.get_character(job.character_key) if job.character_key else None
    if job.character_key and profile is None:
        raise ValueError("角色档案已移除，请重新选择角色后提交。")
    try:
        current_refs = set(canonical(service.store, profile.references)) if profile else set()
        for index, (path, ref_id) in enumerate(zip(job.reference_paths, data["source_ids"], strict=True)):
            if index >= data["character_start"] and (not profile or canonical(service.store, [ref_id])[0] not in current_refs):
                raise ValueError("character reference removed")
            current = service.resolve_reference_path(ref_id) if ref_id else service._validate_allowed_path(path)
            if current != Path(path):
                raise ValueError("reference changed")
    except (OSError, ValueError, PermissionError) as exc:
        raise ValueError("原任务参考图片已失效或不可访问，无法重试。请重新提供原图。") from exc
    if profile:
        profile.name, profile.appearance = data["character_name"], data["appearance"]
    req = ImageGenRequest(
        prompt=data["prompt"], mode=job.mode, reference_paths=list(job.reference_paths),
        character_key=job.character_key, aspect_ratio=job.aspect_ratio, resolution=job.resolution,
        provider=data["provider"], model=data["model"], output_dir=str(service.output_dir),
        options=dict(data["options"]),
    )
    return req, profile
