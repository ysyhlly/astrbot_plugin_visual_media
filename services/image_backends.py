"""Builtin multimodal image generation/edit backends and character consistency checker."""

from __future__ import annotations

import asyncio
import base64
import json
import mimetypes
import uuid
from pathlib import Path
from typing import Any

from chat_dynamics.sdk import LLMGateway

from ..character_check import unchecked, unsupported_reason
from ..defaults import (
    BUILTIN_DEFAULT_MODELS,
    CHARACTER_CHECK_SYSTEM_PROMPT,
    DEFAULT_JOB_TIMEOUT,
    GOOGLE_API_BASE,
    OPENAI_API_BASE,
    REFERENCE_LIMITS,
    SUPPORTED_ASPECT_RATIOS,
    default_model_for_provider,
    normalize_image_provider,
)
from ..models import CharacterProfile, ImageGenRequest, ImageGenResult
from .image_protocols_extra import DashScopeImageBackend, XAIImageBackend, safe_response_json
from .sticker_utils import sniff_image_mime

# Minimal valid 1x1 PNG bytes for zero-dependency mock generation fallback
_TINY_PNG = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR4nGP4/x8AAwAB//wl3FEAAAAASUVORK5CYII="
)

_RETRYABLE_STATUSES = frozenset({408, 429, 500, 502, 503, 504})
_GOOGLE_BLOCK_REASONS: dict[str, str] = {
    "SAFETY": "触发安全策略审核拦截",
    "IMAGE_SAFETY": "生成结果触发图像安全审核拦截",
    "PROHIBITED_CONTENT": "包含禁止生成的内容",
    "BLOCKLIST": "命中敏感词黑名单",
    "RECITATION": "触发版权/复述限制",
}


def _resolve_openai_size(aspect_ratio: str, resolution: str, model: str) -> str:
    m = (model or "").strip().lower()
    if m == "dall-e-2":
        return "1024x1024"
    ar = (aspect_ratio or "1:1").strip()
    is_landscape = ar in {"16:9", "3:2", "4:3", "5:4", "21:9", "2:1"}
    is_portrait = ar in {"9:16", "2:3", "3:4", "4:5", "1:2"}
    if m == "dall-e-3":
        if is_landscape:
            return "1792x1024"
        if is_portrait:
            return "1024x1792"
        return "1024x1024"
    # gpt-image-1 and compatible models
    if is_landscape:
        return "1536x1024"
    if is_portrait:
        return "1024x1536"
    return "1024x1024"


def _normalize_openai_base(raw_base: str) -> str:
    import urllib.parse

    text = str(raw_base or "").strip().rstrip("/")
    if not text:
        return OPENAI_API_BASE
    for suffix in ("/images/generations", "/images/edits"):
        if text.endswith(suffix):
            text = text[: -len(suffix)].rstrip("/")
    parsed = urllib.parse.urlsplit(text)
    if parsed.scheme and parsed.netloc and not parsed.path.strip("/"):
        return f"{text}/v1"
    return text


def _guess_mime(path: Path) -> str:
    mime, _ = mimetypes.guess_type(str(path))
    return mime or "image/png"


def _ext_from_mime(mime: str) -> str:
    low = (mime or "").lower()
    if "jpeg" in low or "jpg" in low:
        return "jpg"
    if "webp" in low:
        return "webp"
    if "gif" in low:
        return "gif"
    return "png"


def _read_existing_files(paths: list[str], limit: int) -> list[tuple[Path, bytes]]:
    if len(paths) > limit:
        raise ValueError(f"参考图片超过后端上限（{limit} 张）。")
    items: list[tuple[Path, bytes]] = []
    for raw_path in paths:
        p = Path(raw_path)
        if not p.is_file():
            raise ValueError("参考图片已失效，请重新提供原图。")
        items.append((p, p.read_bytes()))
    return items


def _filter_existing_paths(paths: list[str], limit: int) -> list[str]:
    return [p for p in paths[:limit] if Path(p).is_file()]


def _save_image_bytes(data: bytes, output_dir: Path, *, ext: str = "png") -> str:
    output_dir.mkdir(parents=True, exist_ok=True)
    path = output_dir / f"gen_{uuid.uuid4().hex[:12]}.{ext}"
    path.write_bytes(data)
    return str(path)


class BuiltinImageBackend:
    """Default ``visual.image_backend`` slot provider (Google, OpenAI, xAI, DashScope, or Mock)."""

    def __init__(
        self,
        *,
        provider: str = "google",
        api_base: str = "",
        api_key: str = "",
        model: str = "gemini-2.5-flash-image-preview",
        timeout: float = DEFAULT_JOB_TIMEOUT,
        output_dir: str | Path = ".",
        proxy: str = "",
        max_attempts: int = 3,
        smart_retry: bool = True,
    ) -> None:
        self.provider = normalize_image_provider(provider, default="google")
        self.api_base = (api_base or "").strip().rstrip("/")
        self.api_key = (api_key or "").strip()
        self.model = (model or default_model_for_provider(self.provider)).strip()
        self.timeout = max(5.0, float(timeout))
        self.output_dir = Path(output_dir)
        self.proxy = (proxy or "").strip()
        self.max_attempts = max(1, min(10, int(max_attempts)))
        self.smart_retry = bool(smart_retry)

    def _effective_model(self, provider: str, req_model: str) -> str:
        explicit = (req_model or "").strip()
        if explicit:
            return explicit
        cur = (self.model or "").strip()
        target_default = default_model_for_provider(provider)
        if not cur or (cur in BUILTIN_DEFAULT_MODELS and cur != target_default):
            return target_default
        return cur

    async def __call__(self, req: ImageGenRequest) -> ImageGenResult:
        provider = normalize_image_provider(req.provider or self.provider, default="google")
        model = self._effective_model(provider, req.model)
        out_dir = Path(req.output_dir) if req.output_dir else self.output_dir

        if provider == "mock":
            return await self._generate_mock(req, model=model, output_dir=out_dir)
        if provider == "openai":
            return await self._generate_openai(req, model=model, output_dir=out_dir)
        if provider == "google":
            return await self._generate_google(req, model=model, output_dir=out_dir)
        if provider == "xai":
            backend = XAIImageBackend(
                api_base=self.api_base,
                api_key=self.api_key,
                model=model,
                timeout=self.timeout,
                output_dir=out_dir,
                proxy=self.proxy,
                max_attempts=self.max_attempts,
                smart_retry=self.smart_retry,
            )
            return await backend.generate(req)
        if provider == "dashscope":
            backend = DashScopeImageBackend(
                api_base=self.api_base,
                api_key=self.api_key,
                model=model,
                timeout=self.timeout,
                output_dir=out_dir,
                proxy=self.proxy,
                max_attempts=self.max_attempts,
                smart_retry=self.smart_retry,
            )
            return await backend.generate(req)
        raise ValueError(f"Unsupported builtin image provider: {provider}")

    async def _generate_mock(
        self, req: ImageGenRequest, *, model: str, output_dir: Path
    ) -> ImageGenResult:
        def _write() -> str:
            return _save_image_bytes(_TINY_PNG, output_dir, ext="png")

        path = await asyncio.to_thread(_write)
        return ImageGenResult(
            output_paths=[path],
            text_response=f"[mock:{req.mode}] {req.prompt[:120]}",
            provider_id="builtin",
            model=model or "mock-image",
            metadata={"mode": req.mode, "references": len(req.reference_paths)},
        )

    async def _generate_google(
        self, req: ImageGenRequest, *, model: str, output_dir: Path
    ) -> ImageGenResult:
        if not self.api_key:
            raise RuntimeError("Google image backend requires image_api_key.")
        import aiohttp

        base = self.api_base or GOOGLE_API_BASE
        if not base.endswith(("/v1beta", "/v1")):
            base = f"{base}/v1beta"
        url = f"{base}/models/{model}:generateContent"

        parts: list[dict[str, Any]] = [{"text": req.prompt}]
        ref_files = await asyncio.to_thread(_read_existing_files, req.reference_paths, REFERENCE_LIMITS["google"])
        for path, raw in ref_files:
            parts.append(
                {
                    "inlineData": {
                        "mimeType": sniff_image_mime(raw, path.suffix.lstrip(".")),
                        "data": base64.b64encode(raw).decode("ascii"),
                    }
                }
            )

        gen_cfg: dict[str, Any] = {"responseModalities": ["TEXT", "IMAGE"]}
        image_cfg: dict[str, Any] = {}
        if req.aspect_ratio in SUPPORTED_ASPECT_RATIOS:
            image_cfg["aspectRatio"] = req.aspect_ratio
        if req.resolution in {"1K", "2K", "4K"}:
            image_cfg["imageSize"] = req.resolution
        if image_cfg:
            gen_cfg["imageConfig"] = image_cfg

        payload = {"contents": [{"role": "user", "parts": parts}], "generationConfig": gen_cfg}
        headers = {"x-goog-api-key": self.api_key, "Content-Type": "application/json"}
        proxy = self.proxy or None

        timeout_cfg = aiohttp.ClientTimeout(total=self.timeout)
        attempts = self.max_attempts if self.smart_retry else 1
        data: Any = None
        async with aiohttp.ClientSession(timeout=timeout_cfg) as session:
            for attempt in range(attempts):
                try:
                    async with session.post(url, headers=headers, json=payload, proxy=proxy) as resp:
                        data = await safe_response_json(resp)
                        if resp.status >= 400:
                            msg = (
                                (data.get("error") or {}).get("message")
                                if isinstance(data, dict) and isinstance(data.get("error"), dict)
                                else (data.get("_raw_text") if isinstance(data, dict) and "_raw_text" in data else str(data))
                            )
                            if resp.status in _RETRYABLE_STATUSES and attempt < attempts - 1:
                                await asyncio.sleep(min(6.0, 0.8 * (2**attempt)))
                                continue
                            raise RuntimeError(f"Google image API error ({resp.status}): {msg}")
                        break
                except (aiohttp.ClientError, TimeoutError):
                    if attempt < attempts - 1:
                        await asyncio.sleep(min(6.0, 0.8 * (2**attempt)))
                        continue
                    raise

        return await self._parse_google_response(data if isinstance(data, dict) else {}, model=model, output_dir=output_dir)

    async def _parse_google_response(
        self, data: dict[str, Any], *, model: str, output_dir: Path
    ) -> ImageGenResult:
        output_paths: list[str] = []
        texts: list[str] = []
        finish_reasons: list[str] = []
        for cand in data.get("candidates") or []:
            if isinstance(cand, dict) and cand.get("finishReason"):
                finish_reasons.append(str(cand["finishReason"]).upper())
            content = cand.get("content") or {}
            for part in content.get("parts") or []:
                if isinstance(part.get("text"), str) and part["text"].strip():
                    texts.append(part["text"].strip())
                inline = part.get("inlineData") or part.get("inline_data")
                if isinstance(inline, dict) and inline.get("data"):
                    raw = base64.b64decode(inline["data"])
                    ext = _ext_from_mime(str(inline.get("mimeType") or inline.get("mime_type") or "image/png"))
                    saved = await asyncio.to_thread(_save_image_bytes, raw, output_dir, ext=ext)
                    output_paths.append(saved)
        if not output_paths:
            block_reason = str((data.get("promptFeedback") or {}).get("blockReason") or "").upper()
            for reason in [block_reason, *finish_reasons]:
                if reason in _GOOGLE_BLOCK_REASONS:
                    raise RuntimeError(f"Google 生图审核拦截（{reason}）：{_GOOGLE_BLOCK_REASONS[reason]}")
            raise RuntimeError(texts[0] if texts else "Google image API returned no images.")
        return ImageGenResult(
            output_paths=output_paths,
            text_response="\n".join(texts),
            provider_id="builtin",
            model=model,
        )

    async def _generate_openai(
        self, req: ImageGenRequest, *, model: str, output_dir: Path
    ) -> ImageGenResult:
        if not self.api_key:
            raise RuntimeError("OpenAI image backend requires image_api_key.")
        import aiohttp

        base = _normalize_openai_base(self.api_base)
        headers = {"Authorization": f"Bearer {self.api_key}"}
        eff_model = model or "gpt-image-1"
        size = _resolve_openai_size(req.aspect_ratio, req.resolution, eff_model)
        ref_files = await asyncio.to_thread(_read_existing_files, req.reference_paths, REFERENCE_LIMITS["openai"])
        is_edit = req.mode == "edit" or bool(ref_files)
        if is_edit and not ref_files:
            raise ValueError("OpenAI image edit requires at least one reference image.")
        proxy = self.proxy or None
        attempts = self.max_attempts if self.smart_retry else 1

        timeout_cfg = aiohttp.ClientTimeout(total=self.timeout)
        data: Any = None
        async with aiohttp.ClientSession(timeout=timeout_cfg) as session:
            for attempt in range(attempts):
                try:
                    if is_edit and ref_files:
                        url = f"{base}/images/edits"
                        form = aiohttp.FormData()
                        form.add_field("model", eff_model)
                        form.add_field("prompt", req.prompt)
                        form.add_field("size", size)
                        for idx, (ref, raw) in enumerate(ref_files):
                            mime = sniff_image_mime(raw, ref.suffix.lstrip("."))
                            ext = _ext_from_mime(mime)
                            form.add_field(
                                "image[]" if len(ref_files) > 1 else "image",
                                raw,
                                filename=f"ref_{idx}.{ext}",
                                content_type=mime,
                            )
                        async with session.post(url, headers=headers, data=form, proxy=proxy) as resp:
                            data = await safe_response_json(resp)
                            if resp.status >= 400:
                                msg = (
                                    (data.get("error") or {}).get("message")
                                    if isinstance(data, dict) and isinstance(data.get("error"), dict)
                                    else (data.get("_raw_text") if isinstance(data, dict) and "_raw_text" in data else str(data))
                                )
                                if resp.status in _RETRYABLE_STATUSES and attempt < attempts - 1:
                                    await asyncio.sleep(min(6.0, 0.8 * (2**attempt)))
                                    continue
                                raise RuntimeError(f"OpenAI edit API error ({resp.status}): {msg}")
                            break
                    else:
                        url = f"{base}/images/generations"
                        body: dict[str, Any] = {
                            "model": eff_model,
                            "prompt": req.prompt,
                            "size": size,
                        }
                        if not eff_model.lower().startswith("gpt-image"):
                            body["response_format"] = str(req.options.get("response_format") or "b64_json")
                        elif req.options.get("quality"):
                            body["quality"] = str(req.options["quality"])
                        if req.options.get("n"):
                            body["n"] = max(1, min(10, int(req.options["n"])))
                        async with session.post(
                            url, headers={**headers, "Content-Type": "application/json"}, json=body, proxy=proxy
                        ) as resp:
                            data = await safe_response_json(resp)
                            if resp.status >= 400:
                                msg = (
                                    (data.get("error") or {}).get("message")
                                    if isinstance(data, dict) and isinstance(data.get("error"), dict)
                                    else (data.get("_raw_text") if isinstance(data, dict) and "_raw_text" in data else str(data))
                                )
                                if resp.status in _RETRYABLE_STATUSES and attempt < attempts - 1:
                                    await asyncio.sleep(min(6.0, 0.8 * (2**attempt)))
                                    continue
                                raise RuntimeError(f"OpenAI image API error ({resp.status}): {msg}")
                            break
                except (aiohttp.ClientError, TimeoutError):
                    if attempt < attempts - 1:
                        await asyncio.sleep(min(6.0, 0.8 * (2**attempt)))
                        continue
                    raise

            output_paths: list[str] = []
            for item in (data.get("data") or []) if isinstance(data, dict) else []:
                if not isinstance(item, dict):
                    continue
                if item.get("b64_json"):
                    raw = base64.b64decode(item["b64_json"])
                    saved = await asyncio.to_thread(_save_image_bytes, raw, output_dir, ext="png")
                    output_paths.append(saved)
                elif isinstance(item.get("url"), str) and item["url"].strip():
                    async with session.get(item["url"].strip(), proxy=proxy) as dresp:
                        if dresp.status >= 400:
                            raise RuntimeError(f"Failed to download OpenAI image ({dresp.status}).")
                        raw = await dresp.read()
                        if raw:
                            ext = _ext_from_mime(str(dresp.headers.get("Content-Type") or "image/png"))
                            saved = await asyncio.to_thread(_save_image_bytes, raw, output_dir, ext=ext)
                            output_paths.append(saved)

        if not output_paths:
            raise RuntimeError("OpenAI image API returned no image data.")
        return ImageGenResult(
            output_paths=output_paths,
            text_response="",
            provider_id="builtin",
            model=eff_model,
        )


def parse_character_check_response(
    raw: str, checked: int, total: int, ref_count: int
) -> dict[str, Any]:
    """Strictly validate VLM JSON response for character reference consistency."""
    if not isinstance(raw, str) or len(raw) > 32768:
        raise ValueError("invalid_vision_response")
    cleaned = raw.strip()
    if cleaned.startswith("```") and cleaned.endswith("```"):
        cleaned = cleaned.split("\n", 1)[-1].rsplit("```", 1)[0].strip()
    parsed = json.loads(cleaned)
    if not isinstance(parsed, dict) or parsed.get("status") not in {"pass", "mismatch", "unknown"}:
        raise ValueError("invalid_vision_response")
    issues = parsed.get("issues")
    reason = parsed.get("reason")
    if (
        not isinstance(issues, list)
        or len(issues) > 12
        or any(not isinstance(i, str) or not i.strip() for i in issues)
    ):
        raise ValueError("invalid_vision_issues")
    if not isinstance(reason, str) or not reason.strip():
        raise ValueError("missing_vision_reason")

    status = str(parsed["status"])
    if status == "pass" and issues:
        status, reason = "unknown", "contradictory_vision_response"
    elif status == "mismatch" and not issues:
        status, reason = "unknown", "mismatch_without_evidence"
    elif status == "pass" and checked != total:
        status, reason = "unknown", "partial_image_check"

    return {
        "status": status,
        "issues": [i.strip()[:300] for i in issues[:6]],
        "reason": reason.strip()[:400],
        "checked_images": checked,
        "total_images": total,
        "reference_count": ref_count,
    }


class CharacterChecker:
    """Conservative, bounded consistency check comparing outputs against character references."""

    def __init__(
        self,
        llm: LLMGateway | None = None,
        *,
        enabled: bool = False,
        provider_id: str = "",
        max_images: int = 2,
        timeout: float = 60.0,
    ) -> None:
        self.llm = llm
        self.enabled = enabled
        self.provider_id = str(provider_id or "").strip()
        self.max_images = max(1, min(6, int(max_images)))
        self.timeout = max(5.0, float(timeout))

    async def check(
        self,
        profile: CharacterProfile,
        output_paths: list[str],
        reference_paths: list[str],
        prompt: str,
        *,
        force_enable: bool = False,
    ) -> dict[str, Any]:
        if not (self.enabled or force_enable):
            return {"status": "skipped", "issues": [], "reason": "check_disabled"}
        provider = self.provider_id
        if reason := unsupported_reason(provider):
            return unchecked("unsupported_check_provider", reason)
        if self.llm is None:
            return unchecked("llm_unavailable", "核对服务不可用。")

        valid_outs = await asyncio.to_thread(_filter_existing_paths, output_paths, self.max_images)
        valid_refs = await asyncio.to_thread(_filter_existing_paths, reference_paths, 2)
        if not valid_outs or not valid_refs:
            return unchecked("missing_output_or_reference", "缺少可用的角色参考图或输出图。")
        if provider != self.provider_id or unsupported_reason(provider):
            return unchecked("check_provider_changed", "核对模型配置已变化。")

        user_prompt = (
            f"First {len(valid_refs)} image(s) are character references; "
            f"remaining {len(valid_outs)} image(s) are generated outputs.\n"
            + json.dumps(
                {
                    "character": profile.name,
                    "appearance": profile.appearance,
                    "request": prompt[:2000],
                },
                ensure_ascii=False,
                separators=(",", ":"),
            )
        )
        try:
            raw = await self.llm.chat(
                user_prompt,
                system=CHARACTER_CHECK_SYSTEM_PROMPT,
                provider_id=provider,
                local_only=True,
                require_vision=True,
                timeout=self.timeout,
                image_urls=valid_refs + valid_outs,
            )
            return parse_character_check_response(
                raw, len(valid_outs), len(output_paths), len(valid_refs)
            )
        except Exception as exc:
            return unchecked(f"check_failed:{type(exc).__name__}", "核对失败，请检查本地识图授权和模型配置。")
