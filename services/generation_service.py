"""Image generation/editing orchestration, character references, and slim SQLite job tracking."""

from __future__ import annotations

import asyncio
import re
import time
import uuid
from pathlib import Path
from typing import Any

from chat_dynamics.sdk import BUILTIN_PROVIDER_ID, ExtensionHandle

from ..character_check import unchecked, unsupported_reason
from ..defaults import DEFAULT_JOB_TIMEOUT, MAX_CHARACTER_REFS, SUPPORTED_ASPECT_RATIOS, normalize_image_provider
from ..models import CharacterProfile, ImageGenRequest, ImageGenResult, ImageJob
from ..store import VisualStore
from .character_references import canonical, update_profile
from .generation_inputs import (
    backend_identity,
    check_outputs,
    collect_references,
    current_check_images,
    restore_inputs,
    snapshot,
)
from .image_backends import BuiltinImageBackend, CharacterChecker
from .image_protocols_extra import _XAI_ASPECT_RATIOS
from .job_recovery import reconcile
from .sticker_library import StickerLibraryService

_KEY_RE = re.compile(r"^[\w-]{1,64}$")
_ALLOWED_REF_SCOPES = frozenset({"public", "reference"})


class GenerationService:
    """Coordinates multimodal image generation via SDK ``visual.image_backend`` slot."""

    def __init__(
        self,
        handle: ExtensionHandle,
        store: VisualStore,
        library: StickerLibraryService,
        data_dir: str | Path,
        *,
        backend: BuiltinImageBackend | None = None,
        checker: CharacterChecker | None = None,
        templates: Any = None,
        limits: Any = None,
        config_getter: Any = None,
        allowed_dirs: list[str | Path] | None = None,
    ) -> None:
        self.handle = handle
        self.store = store
        self.library = library
        self.data_dir = Path(data_dir).resolve()
        self.output_dir = self.data_dir / "generated"
        self.output_dir.mkdir(parents=True, exist_ok=True)
        self.allowed_dirs: list[Path] = [self.data_dir]
        for d in allowed_dirs or []:
            self.allowed_dirs.append(Path(d).resolve())
        self.backend = backend or BuiltinImageBackend(output_dir=self.output_dir)
        self.checker = checker or CharacterChecker(llm=handle.llm, enabled=False)
        self.templates = templates
        self.limits = limits
        self._config_getter = config_getter
        self._recent_jobs: dict[str, ImageJob] = {}
        self._bg_tasks: set[asyncio.Task[Any]] = set()
        self._stopped: bool = False
        self._running: set[str] = set()
        reconcile(store)
        self._gen_sem: asyncio.Semaphore | None = None
        self._gen_sem_limit: int = 0
        self._gen_sem_loop_id: int = 0

        self.handle.register_slot(
            "visual.image_backend", BUILTIN_PROVIDER_ID, self.backend,
            label="内置多模态生图后端（Google / OpenAI / xAI / 阿里云 DashScope）",
            description="默认多模态图像生成与编辑后端，支持 Google/OpenAI/xAI/DashScope 协议、参考图与角色形象核对。",
            is_builtin=True,
        )

    def stop(self) -> None:
        if self._stopped:
            return
        self._stopped = True
        reconcile(self.store)
        for task in list(self._bg_tasks):
            if not task.done():
                task.cancel()
        self._bg_tasks.clear()

    def _is_disposed(self) -> bool:
        return self._stopped or bool(getattr(self.handle, "disposed", False))

    def _remember_job(self, job: ImageJob, *, persist: bool) -> None:
        if self._is_disposed():
            return
        if persist:
            self.store.upsert_job(job)
            self._recent_jobs.pop(job.job_id, None)
            return
        if len(self._recent_jobs) >= 64 and job.job_id not in self._recent_jobs:
            self._recent_jobs.pop(next(iter(self._recent_jobs)), None)
        self._recent_jobs[job.job_id] = job

    def get_job(self, job_id: str) -> ImageJob | None:
        return self.store.get_job(job_id) or self._recent_jobs.get(job_id)

    def _cfg(self) -> dict[str, Any]:
        val = self._config_getter() if callable(self._config_getter) else None
        return val if isinstance(val, dict) else {}

    def _validate_allowed_path(self, raw_path: str | Path) -> Path:
        resolved = Path(raw_path).resolve()
        if not any(resolved.is_relative_to(root) for root in self.allowed_dirs):
            raise PermissionError(f"Reference path outside allowed directories: {raw_path}")
        if not resolved.is_file():
            raise ValueError(f"Reference file missing on disk: {raw_path}")
        return resolved

    # ── Character Reference Profiles ──────────────────────────────────────

    def resolve_reference_path(self, ref_id: str) -> Path:
        """Resolve a sticker ID or SHA-256 hash to a safe local reference image path."""
        entry = self.store.get_sticker(ref_id) or self.store.get_sticker_by_sha256(ref_id)
        if entry is None:
            raise ValueError(f"Character reference sticker not found: {ref_id}")
        if entry.scope_mode not in _ALLOWED_REF_SCOPES:
            raise ValueError("Character reference must have scope_mode 'public' or 'reference'.")
        return self._validate_allowed_path(entry.file_path)

    def _get_gen_semaphore(self) -> asyncio.Semaphore:
        limit = max(1, min(16, int(self._cfg().get("generation_max_concurrency", 3) or 3)))
        loop_id = id(asyncio.get_running_loop())
        if self._gen_sem is None or self._gen_sem_limit != limit or self._gen_sem_loop_id != loop_id:
            self._gen_sem = asyncio.Semaphore(limit)
            self._gen_sem_limit = limit
            self._gen_sem_loop_id = loop_id
        return self._gen_sem

    def _prune_generated_cache_and_history(self) -> None:
        cfg = self._cfg()
        max_mb = float(cfg.get("image_cache_max_size_mb", 256.0) or 0.0)
        if max_mb > 0 and self.output_dir.is_dir():
            max_bytes = int(max_mb * 1024 * 1024)
            files = sorted(
                (p for p in self.output_dir.iterdir() if p.is_file() and not p.name.startswith(".")),
                key=lambda p: p.stat().st_mtime,
            )
            total = sum(p.stat().st_size for p in files)
            for p in files:
                if total <= max_bytes:
                    break
                try:
                    sz = p.stat().st_size
                    p.unlink(missing_ok=True)
                    total -= sz
                except OSError:
                    continue
        max_recs = int(cfg.get("history_max_records", 500) or 0)
        if max_recs > 0:
            self.store.prune_old_jobs(max_records=max_recs)

    def _max_refs_limit(self) -> int:
        return max(1, min(12, int(self._cfg().get("max_character_refs", MAX_CHARACTER_REFS) or MAX_CHARACTER_REFS)))

    async def save_character(self, data: dict[str, Any]) -> CharacterProfile:
        key = str(data.get("key") or "").strip()
        if not _KEY_RE.fullmatch(key):
            raise ValueError("Character key must be 1-64 alphanumeric/underscore/hyphen characters.")
        raw_refs = data.get("references") or []
        max_refs = self._max_refs_limit()
        if not isinstance(raw_refs, list) or len(raw_refs) > max_refs:
            raise ValueError(f"At most {max_refs} reference images allowed.")
        refs = list(dict.fromkeys(str(r).strip() for r in raw_refs if str(r or "").strip()))

        isolate = bool(data.get("isolate_references", False))
        profile = CharacterProfile(
            key=key,
            name=str(data.get("name") or key).strip()[:80],
            appearance=str(data.get("appearance") or "").strip()[:4000],
            style=str(data.get("style") or "").strip()[:2000],
            references=refs,
            isolate_references=isolate,
            updated_at=time.time(),
        )
        update_profile(self, key, profile)
        return profile

    def list_characters(self) -> list[CharacterProfile]:
        return self.store.list_characters()

    def get_character(self, key: str) -> CharacterProfile | None:
        return self.store.get_character(key)

    def delete_character(self, key: str, *, restore_references: bool = True) -> bool:
        return update_profile(self, key, None, restore=restore_references)

    async def update_character_references(
        self,
        key: str,
        *,
        action: str,
        sticker_ids: list[str],
        isolate_references: bool | None = None,
    ) -> CharacterProfile:
        profile = self.store.get_character(key)
        if profile is None:
            raise KeyError(f"Character profile not found: {key}")
        clean_ids = list(dict.fromkeys(str(s).strip() for s in sticker_ids if str(s or "").strip()))
        clean_ids = canonical(self.store, clean_ids)
        profile.references = canonical(self.store, profile.references)
        if action == "attach":
            refs = list(dict.fromkeys([*profile.references, *clean_ids]))
        elif action == "detach":
            drop = set(clean_ids)
            refs = [r for r in profile.references if r not in drop]
        else:
            raise ValueError(f"Unsupported reference action: {action}")
        isolate = profile.isolate_references if isolate_references is None else bool(isolate_references)
        return await self.save_character(
            {
                "key": profile.key,
                "name": profile.name,
                "appearance": profile.appearance,
                "style": profile.style,
                "references": refs,
                "isolate_references": isolate,
            }
        )

    async def test_character_check(
        self,
        key: str,
        *,
        job_id: str = "",
        sticker_id: str = "",
        image_base64: str = "",
        prompt: str = "",
    ) -> dict[str, Any]:
        """Run an on-demand VLM character consistency check against a job output, sticker, or base64 image."""
        import base64

        profile = self.store.get_character(key)
        if profile is None:
            raise KeyError(f"Character profile not found: {key}")
        if reason := unsupported_reason(self.checker.provider_id):
            return unchecked("unsupported_check_provider", reason)
        ref_paths = await asyncio.to_thread(
            self._collect_reference_paths, profile=profile, reference_ids=None, reference_paths=None
        )
        target_paths: list[str] = []
        temp_file: Path | None = None
        used_prompt = prompt
        if job_id:
            job = self.get_job(job_id)
            if job is None:
                raise KeyError(f"Generation job not found: {job_id}")
            target_paths = await asyncio.to_thread(check_outputs, self, job)
            used_prompt = used_prompt or job.prompt
        elif sticker_id:
            target_paths = [str(await asyncio.to_thread(self.resolve_reference_path, sticker_id))]
        elif image_base64:
            raw_b64 = image_base64.strip()
            if "," in raw_b64 and raw_b64.lower().startswith("data:"):
                raw_b64 = raw_b64.split(",", 1)[1]
            raw = base64.b64decode(raw_b64, validate=False)
            if not raw:
                raise ValueError("Empty image_base64 for character check.")
            temp_file = self.output_dir / f".check_{uuid.uuid4().hex[:10]}.png"
            await asyncio.to_thread(temp_file.write_bytes, raw)
            target_paths = [str(temp_file)]
        else:
            raise ValueError("Provide job_id, sticker_id, or image_base64 to test character consistency.")

        try:
            return await self.checker.check(profile, target_paths, ref_paths, used_prompt, force_enable=True)
        finally:
            if temp_file is not None:
                await asyncio.to_thread(temp_file.unlink, True)

    async def retry_job(self, job_id: str, *, background: bool = False) -> ImageJob:
        old = self.get_job(job_id)
        if old is None:
            raise KeyError(f"Generation job not found: {job_id}")
        if job_id in self._running or old.status not in {"completed", "failed"}:
            raise ValueError("任务仍在执行，请在任务结束后重试。")
        req, profile = restore_inputs(self, old)
        retry = dict(old.retry_snapshot or {})
        return await self._submit_prepared(
            req, profile, old.prompt, retry, old.requester_scope, old.requester_user, background,
        )

    def delete_job(self, job_id: str, *, remove_files: bool = False) -> bool:
        job = self.get_job(job_id)
        if job is None:
            return False
        if job_id in self._running or job.status not in {"completed", "failed"}:
            raise ValueError("任务仍在执行，请在任务结束后删除。")
        cached = self._recent_jobs.pop(job_id, None)
        deleted = self.store.delete_job(job_id) or cached is not None
        if deleted and remove_files:
            for raw in job.output_paths:
                try:
                    p = self._validate_allowed_path(raw)
                    p.unlink(missing_ok=True)
                except (PermissionError, ValueError, OSError):
                    continue
        return deleted

    # ── Generation & Editing Jobs ─────────────────────────────────────────

    def _compose_prompt(self, prompt: str, profile: CharacterProfile | None) -> str:
        clean = str(prompt or "").strip()
        if not clean:
            raise ValueError("prompt is required.")
        if profile is None:
            return clean
        hints = [f"Character: {profile.name}"]
        if profile.appearance:
            hints.append(f"Appearance: {profile.appearance}")
        if profile.style:
            hints.append(f"Style: {profile.style}")
        return f"{clean}\n\n" + "\n".join(hints)

    def _collect_reference_paths(
        self,
        *,
        profile: CharacterProfile | None,
        reference_ids: list[str] | None,
        reference_paths: list[str] | None,
    ) -> list[str]:
        provider = normalize_image_provider(self.backend.provider)
        return collect_references(self, profile, reference_ids, reference_paths, provider).paths

    async def submit_job(
        self,
        *,
        prompt: str,
        mode: str = "generate",
        character_key: str = "",
        template_id: str = "",
        reference_ids: list[str] | None = None,
        reference_paths: list[str] | None = None,
        aspect_ratio: str = "",
        resolution: str = "",
        provider: str = "",
        model: str = "",
        requester_scope: str = "",
        requester_user: str = "",
        persona_id: str = "",
        background: bool = False,
        run_character_check: bool | None = None,
        options: dict[str, Any] | None = None,
    ) -> ImageJob:
        """Create and execute (inline or via LLMGateway bounded queue) an image job."""
        cfg = self._cfg()
        merged_options = dict(options or {})
        effective_prompt = str(prompt or "").strip()

        # Render prompt template if specified
        tpl_ar = ""
        tpl_res = ""
        if template_id and self.templates is not None:
            rendered = self.templates.render(template_id, effective_prompt, record_use=True)
            effective_prompt = rendered["prompt"]
            tpl_ar = rendered.get("aspect_ratio") or ""
            tpl_res = rendered.get("resolution") or ""
            if rendered.get("negative_prompt") and "negative_prompt" not in merged_options:
                merged_options["negative_prompt"] = rendered["negative_prompt"]

        job_mode = "edit" if mode == "edit" else "generate"
        eff_provider = normalize_image_provider(provider or self.backend.provider, default="google")
        raw_ar = aspect_ratio or tpl_ar or str(cfg.get("default_aspect_ratio") or "1:1")
        raw_res = resolution or tpl_res or str(cfg.get("default_resolution") or "1K")
        valid_ars = _XAI_ASPECT_RATIOS if eff_provider == "xai" else SUPPORTED_ASPECT_RATIOS
        ar = raw_ar if raw_ar in valid_ars else "1:1"
        res = raw_res if raw_res in {"1K", "2K", "4K"} else "1K"

        profile = self.store.get_character(character_key) if character_key else None
        if character_key and profile is None:
            raise KeyError(f"Character profile not found: {character_key}")

        slot = self.handle.slots.get_active("visual.image_backend")
        builtin = slot == BUILTIN_PROVIDER_ID
        refs = collect_references(self, profile, reference_ids, reference_paths, eff_provider if builtin else "")
        if job_mode == "edit" and not refs.paths:
            raise ValueError("改图需要有效的参考图片，请重新附带原图。")
        req = ImageGenRequest(
            prompt=self._compose_prompt(effective_prompt, profile), mode=job_mode, reference_paths=refs.paths,
            character_key=character_key, aspect_ratio=ar, resolution=res,
            provider=eff_provider if builtin else normalize_image_provider(provider, default=""),
            model=(self.backend._effective_model(eff_provider, model)
                   if builtin and isinstance(self.backend, BuiltinImageBackend) else model),
            output_dir=str(self.output_dir), options=merged_options,
        )
        if run_character_check is None and not self.checker.enabled:
            run_character_check = False
        retry = snapshot(req, refs, profile, slot=slot, run_check=run_character_check, persona_id=persona_id,
                         destination=backend_identity(self) if builtin else "")
        return await self._submit_prepared(req, profile, effective_prompt, retry, requester_scope, requester_user, background)

    async def _submit_prepared(
        self, req: ImageGenRequest, profile: CharacterProfile | None, prompt: str, retry: dict[str, Any],
        requester_scope: str, requester_user: str, background: bool,
    ) -> ImageJob:
        cfg = self._cfg()
        run_character_check = retry.get("run_check")
        now = time.time()
        job = ImageJob(
            job_id=f"job_{uuid.uuid4().hex[:12]}", mode=req.mode, status="queued", prompt=prompt,
            character_key=req.character_key, provider_id=self.handle.slots.get_active("visual.image_backend"),
            model=req.model or self.backend.model, aspect_ratio=req.aspect_ratio, resolution=req.resolution,
            reference_paths=list(req.reference_paths), requester_scope=requester_scope, requester_user=requester_user,
            created_at=now, updated_at=now, retry_snapshot=retry,
        )
        if self._is_disposed():
            raise RuntimeError("视觉服务已停止。")
        save_history = bool(cfg.get("history_enabled", True))
        with self.store.pending_transaction() as db:
            if not db.in_transaction:
                db.execute("BEGIN IMMEDIATE")
            if self.limits is not None:
                allowed, reason = self.limits.check_allowed(group_id=requester_scope, user_id=requester_user)
                if not allowed:
                    raise PermissionError(reason)
            db.execute("INSERT INTO generation_reservations VALUES (?,0)", (job.job_id,))
            self._remember_job(job, persist=save_history)
            if self.limits is not None:
                self.limits.record_job(group_id=requester_scope, user_id=requester_user, job_id=job.job_id)

        if background:
            should_check = self.checker.enabled if run_character_check is None else bool(run_character_check)
            base_timeout = max(float(getattr(self.backend, "timeout", DEFAULT_JOB_TIMEOUT)), 0.05)
            has_check = should_check and profile is not None and bool(job.character_references)
            check_buf = (self.checker.timeout + 15.0) if has_check else 0.0
            auto_redraw = bool(cfg.get("character_check_auto_redraw", True))
            bg_timeout = 2.0 * base_timeout + 2.0 * check_buf if (has_check and auto_redraw) else base_timeout + check_buf

            def _on_drop() -> None:
                if not self._is_disposed() and job.status == "queued":
                    with self.store.pending_transaction() as db:
                        if self.limits is not None:
                            self.limits.release_job(job.job_id)
                        db.execute("DELETE FROM generation_reservations WHERE job_id=?", (job.job_id,))
                        job.status, job.error, job.updated_at = "failed", "background_cancelled", time.time()
                        self._remember_job(job, persist=save_history)

            async def _run_bg() -> ImageJob:
                if self._is_disposed():
                    return job
                task = asyncio.current_task()
                if task is not None:
                    self._bg_tasks.add(task)
                try:
                    return await self._execute_job(
                        job, req, profile, run_character_check, requester_user=requester_user, quota_reserved=True,
                        persist=save_history,
                    )
                finally:
                    if task is not None:
                        self._bg_tasks.discard(task)

            try:
                accepted = self.handle.llm.submit_background(
                    _run_bg, name=f"visual:{job.job_id}", timeout=bg_timeout, on_drop=_on_drop
                )
            except TypeError:
                accepted = self.handle.llm.submit_background(_run_bg, name=f"visual:{job.job_id}", timeout=bg_timeout)
            if not accepted:
                _on_drop()
                job.status, job.error, job.updated_at = "failed", "background_queue_full", time.time()
                self._remember_job(job, persist=save_history)
            return job

        return await self._execute_job(
            job, req, profile, run_character_check, requester_user=requester_user, quota_reserved=True, persist=save_history,
        )

    async def _check_character(self, job: ImageJob, profile: CharacterProfile) -> dict[str, Any]:
        if reason := unsupported_reason(self.checker.provider_id):
            return unchecked("unsupported_check_provider", reason)
        try:
            outputs, references = await asyncio.to_thread(current_check_images, self, job)
        except (OSError, ValueError):
            return unchecked("check_inputs_changed", "输出图或角色参考图已失效或不可用。")
        if self._is_disposed():
            return unchecked("check_cancelled", "核对已取消。")
        try:
            return await self.checker.check(profile, outputs, references, job.prompt, force_enable=True)
        except Exception as exc:
            return unchecked(f"check_failed:{type(exc).__name__}", "核对失败，请检查本地识图授权和模型配置。")

    async def _execute_job(
        self, job: ImageJob, req: ImageGenRequest, profile: CharacterProfile | None, run_character_check: bool | None,
        *, requester_user: str = "", timeout_override: float | None = None, quota_reserved: bool = False,
        persist: bool | None = None,
    ) -> ImageJob:
        cfg = self._cfg()
        save_history = bool(cfg.get("history_enabled", True)) if persist is None else persist
        if self._is_disposed():
            return job
        self._running.add(job.job_id)

        invoke_timeout = (
            float(timeout_override) if timeout_override is not None
            else max(float(getattr(self.backend, "timeout", DEFAULT_JOB_TIMEOUT)), 0.05)
        )
        try:
            async with self._get_gen_semaphore():
                if self._is_disposed():
                    raise asyncio.CancelledError
                job.status, job.updated_at = "running", time.time()
                with self.store.pending_transaction() as db:
                    db.execute("UPDATE generation_reservations SET submitted=1 WHERE job_id=?", (job.job_id,))
                    self._remember_job(job, persist=save_history)
                raw_result = await self.handle.slots.invoke("visual.image_backend", req, timeout=invoke_timeout)
            result = self._normalize_result(raw_result)
            job.status, job.output_paths = "completed", list(result.output_paths)
            job.text_response = result.text_response
            job.provider_id, job.model = result.provider_id or job.provider_id, result.model or job.model

            self._remember_job(job, persist=save_history)
            if self.limits is not None and not quota_reserved and not self._is_disposed():
                self.limits.record_job(group_id=job.requester_scope, user_id=requester_user, job_id=job.job_id)

            should_check = self.checker.enabled if run_character_check is None else bool(run_character_check)
            if run_character_check and profile is None:
                job.check_result = unchecked("missing_character", "未指定角色档案。")
            if should_check and profile is not None and job.output_paths and not self._is_disposed():
                check_res = await self._check_character(job, profile)
                job.check_result = check_res
                if check_res.get("status") == "mismatch" and bool(cfg.get("character_check_auto_redraw", True)) and check_res.get("issues"):
                    issues_hint = "; ".join(str(x) for x in check_res["issues"][:4])
                    redraw_req = ImageGenRequest(
                        prompt=f"{req.prompt}\n\nFix character identity mismatches: {issues_hint}",
                        mode=req.mode, reference_paths=req.reference_paths, character_key=req.character_key,
                        aspect_ratio=req.aspect_ratio, resolution=req.resolution, provider=req.provider,
                        model=req.model, output_dir=req.output_dir, options=req.options,
                    )
                    try:
                        async with self._get_gen_semaphore():
                            redraw_raw = await self.handle.slots.invoke("visual.image_backend", redraw_req, timeout=invoke_timeout)
                        redraw_res = self._normalize_result(redraw_raw)
                        if redraw_res.output_paths:
                            job.output_paths = list(redraw_res.output_paths)
                            job.text_response = redraw_res.text_response or job.text_response
                            recheck = await self._check_character(job, profile)
                            recheck["auto_redrawn"] = True
                            job.check_result = recheck
                    except Exception:
                        pass
            if not self._is_disposed():
                await asyncio.to_thread(self._prune_generated_cache_and_history)
        except asyncio.CancelledError:
            if not (job.status == "completed" and job.output_paths):
                if job.status == "queued" and self.limits is not None and quota_reserved and not self._is_disposed():
                    self.limits.release_job(job.job_id)
                job.status, job.error = "failed", "timeout"
            raise
        except Exception as exc:
            if not (job.status == "completed" and job.output_paths):
                if self.limits is not None and quota_reserved and not self._is_disposed():
                    self.limits.release_job(job.job_id)
                job.status, job.error = "failed", str(exc)[:500]
        finally:
            self._running.discard(job.job_id)
            job.updated_at = time.time()
            if not self._is_disposed():
                with self.store.pending_transaction() as db:
                    self._remember_job(job, persist=save_history)
                    db.execute("DELETE FROM generation_reservations WHERE job_id=?", (job.job_id,))
        return job

    @staticmethod
    def _normalize_result(raw: Any) -> ImageGenResult:
        if isinstance(raw, ImageGenResult):
            return raw
        if isinstance(raw, dict):
            return ImageGenResult(
                output_paths=list(raw.get("output_paths") or []),
                text_response=str(raw.get("text_response") or ""),
                provider_id=str(raw.get("provider_id") or "custom"),
                model=str(raw.get("model") or ""),
                metadata=dict(raw.get("metadata") or {}),
            )
        raise TypeError("visual.image_backend handler must return ImageGenResult or dict.")
