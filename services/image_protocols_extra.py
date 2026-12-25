"""xAI (Grok Imagine) and Alibaba Cloud DashScope image generation & editing protocols."""

from __future__ import annotations

import asyncio
import base64
import math
import time
import urllib.parse
import uuid
from pathlib import Path
from typing import Any

from ..defaults import DASHSCOPE_API_BASE, DEFAULT_JOB_TIMEOUT, REFERENCE_LIMITS, XAI_API_BASE, normalize_image_provider
from ..models import ImageGenRequest, ImageGenResult
from .sticker_utils import sniff_image_mime

_XAI_ASPECT_RATIOS: frozenset[str] = frozenset(
    {
        "1:1", "16:9", "9:16", "4:3", "3:4", "3:2", "2:3", "2:1", "1:2",
        "19.5:9", "9:19.5", "20:9", "9:20", "21:9", "5:2", "auto",
    }
)
_XAI_QUALITIES: frozenset[str] = frozenset({"low", "medium", "auto"})
_RETRYABLE_STATUSES: frozenset[int] = frozenset({408, 429, 500, 502, 503, 504})

_DASHSCOPE_SYNC_PATH = "/api/v1/services/aigc/multimodal-generation/generation"
_DASHSCOPE_ASYNC_T2I_PATH = "/api/v1/services/aigc/text2image/image-synthesis"
_DASHSCOPE_ASYNC_I2I_PATH = "/api/v1/services/aigc/image2image/image-synthesis"
_DASHSCOPE_ASYNC_PREFIXES = ("wanx", "wan2.1", "wan2.2", "wan2.5", "flux", "stable-diffusion")
_QWEN_IMAGE_V1_SIZES: dict[str, str] = {
    "1:1": "1328*1328",
    "16:9": "1664*928",
    "9:16": "928*1664",
    "4:3": "1472*1140",
    "3:4": "1140*1472",
    "3:2": "1584*1056",
    "2:3": "1056*1584",
}
_DASHSCOPE_SIZE_TABLE: dict[tuple[str, str], str] = {
    ("4K", "1:1"): "4096*4096",
    ("4K", "16:9"): "4096*2304",
    ("4K", "9:16"): "2304*4096",
    ("4K", "4:3"): "4096*3072",
    ("4K", "3:4"): "3072*4096",
    ("2K", "1:1"): "2048*2048",
    ("2K", "16:9"): "2688*1536",
    ("2K", "9:16"): "1536*2688",
    ("2K", "4:3"): "2368*1728",
    ("2K", "3:4"): "1728*2368",
    ("1K", "1:1"): "1280*1280",
    ("1K", "16:9"): "1696*960",
    ("1K", "9:16"): "960*1696",
    ("1K", "4:3"): "1472*1104",
    ("1K", "3:4"): "1104*1472",
}
_DASHSCOPE_TIER_PIXELS = {"1K": 1280 * 1280, "2K": 2048 * 2048, "4K": 4096 * 4096}


def _ext_from_mime(mime: str) -> str:
    low = (mime or "").lower()
    if "jpeg" in low or "jpg" in low:
        return "jpg"
    if "webp" in low:
        return "webp"
    if "gif" in low:
        return "gif"
    return "png"


def _save_bytes(data: bytes, output_dir: Path, *, fallback_ext: str = "png") -> str:
    output_dir.mkdir(parents=True, exist_ok=True)
    ext = _ext_from_mime(sniff_image_mime(data, fallback_ext))
    path = output_dir / f"gen_{uuid.uuid4().hex[:12]}.{ext}"
    path.write_bytes(data)
    return str(path)


def _read_ref_data_uris(paths: list[str], limit: int) -> list[str]:
    if len(paths) > limit:
        raise ValueError(f"参考图片超过后端上限（{limit} 张）。")
    uris: list[str] = []
    for raw in paths:
        text = str(raw or "").strip()
        if text.startswith(("data:image/", "http://", "https://")):
            uris.append(text)
            continue
        p = Path(text)
        if not p.is_file():
            raise ValueError("参考图片已失效，请重新提供原图。")
        data = p.read_bytes()
        mime = sniff_image_mime(data, p.suffix.lstrip("."))
        b64 = base64.b64encode(data).decode("ascii")
        uris.append(f"data:{mime};base64,{b64}")
    return uris


async def _download_to_dir(session: Any, url: str, output_dir: Path, *, proxy: str | None = None) -> str:
    async with session.get(url, proxy=proxy) as resp:
        if resp.status >= 400:
            raise RuntimeError(f"Failed to download generated image ({resp.status}): {url[:120]}")
        raw = await resp.read()
        if not raw:
            raise RuntimeError(f"Empty image response from {url[:120]}")
    return await asyncio.to_thread(_save_bytes, raw, output_dir)


async def safe_response_json(resp: Any) -> Any:
    """Safely parse JSON body without crashing on HTML/plain-text gateway errors."""
    try:
        return await resp.json(content_type=None)
    except Exception:
        text_fn = getattr(resp, "text", None)
        if callable(text_fn):
            try:
                raw = str(await text_fn() or "").strip()
                if raw:
                    return {"_raw_text": raw[:300]}
            except Exception:
                pass
        read_fn = getattr(resp, "read", None)
        if callable(read_fn):
            try:
                raw_b = await read_fn()
                if raw_b:
                    return {"_raw_text": bytes(raw_b).decode("utf-8", errors="replace").strip()[:300]}
            except Exception:
                pass
        return {"_raw_text": f"non-JSON HTTP {getattr(resp, 'status', '?')}"}


def _extract_error_msg(data: Any) -> str:
    if isinstance(data, dict):
        if "_raw_text" in data:
            return str(data["_raw_text"])
        err = data.get("error")
        if isinstance(err, dict) and err.get("message"):
            return str(err["message"])
        if data.get("message"):
            return str(data["message"])
        if data.get("code"):
            return str(data["code"])
        if err is not None:
            return str(err)
    return str(data)[:300]


def _normalize_xai_base(raw_base: str) -> str:
    text = str(raw_base or "").strip().rstrip("/")
    if not text:
        return XAI_API_BASE
    for suffix in ("/images/generations", "/images/edits"):
        if text.endswith(suffix):
            text = text[: -len(suffix)].rstrip("/")
    parsed = urllib.parse.urlsplit(text)
    if parsed.scheme and parsed.netloc:
        path = parsed.path.rstrip("/")
        if not path:
            norm_path = "/v1"
        elif path.endswith("/v1") or "/v1/" in f"{path}/":
            norm_path = path
        else:
            norm_path = f"{path}/v1"
        return urllib.parse.urlunsplit((parsed.scheme, parsed.netloc, norm_path, "", "")).rstrip("/")
    return text if text.endswith("/v1") else f"{text}/v1"


def _normalize_dashscope_base(raw_base: str) -> str:
    text = str(raw_base or "").strip().rstrip("/")
    if not text:
        return DASHSCOPE_API_BASE
    for suffix in (_DASHSCOPE_SYNC_PATH, _DASHSCOPE_ASYNC_T2I_PATH, _DASHSCOPE_ASYNC_I2I_PATH, "/api/v1"):
        if text.endswith(suffix):
            text = text[: -len(suffix)]
            break
    return text.rstrip("/") or DASHSCOPE_API_BASE


def _resolve_dashscope_size(aspect_ratio: str, resolution: str, model: str, *, has_ref: bool) -> str:
    model_lc = (model or "").strip().lower()
    ratio = (aspect_ratio or "1:1").strip().replace("×", ":").replace("x", ":")
    if model_lc in {"qwen-image", "qwen-image-plus"}:
        return _QWEN_IMAGE_V1_SIZES.get(ratio, "1328*1328")
    tier = (resolution or "2K").strip().upper()
    if tier not in _DASHSCOPE_TIER_PIXELS:
        tier = "2K"
    if tier == "4K" and (has_ref or not model_lc.startswith("wan2.7-image-pro")):
        tier = "2K"
    if (tier, ratio) in _DASHSCOPE_SIZE_TABLE:
        return _DASHSCOPE_SIZE_TABLE[(tier, ratio)]
    parts = ratio.split(":", 1)
    if len(parts) == 2:
        try:
            rw, rh = float(parts[0]), float(parts[1])
            if rw > 0 and rh > 0:
                budget = _DASHSCOPE_TIER_PIXELS[tier]
                h = round(math.sqrt(budget / (rw / rh)))
                w = round(h * rw / rh)
                w = max(512, min(4096, round(w / 16) * 16))
                h = max(512, min(4096, round(h / 16) * 16))
                return f"{w}*{h}"
        except ValueError:
            pass
    return _DASHSCOPE_SIZE_TABLE[(tier, "1:1")]


class XAIImageBackend:
    """xAI Grok Imagine `/v1/images/generations` and JSON `/v1/images/edits` backend."""

    def __init__(
        self,
        *,
        api_base: str = "",
        api_key: str = "",
        model: str = "grok-imagine-image",
        timeout: float = DEFAULT_JOB_TIMEOUT,
        output_dir: str | Path = ".",
        proxy: str = "",
        max_attempts: int = 3,
        smart_retry: bool = True,
    ) -> None:
        self.api_base = _normalize_xai_base(api_base)
        self.api_key = (api_key or "").strip()
        self.model = (model or "grok-imagine-image").strip()
        self.timeout = max(5.0, float(timeout))
        self.output_dir = Path(output_dir)
        self.proxy = (proxy or "").strip()
        self.max_attempts = max(1, min(10, int(max_attempts)))
        self.smart_retry = bool(smart_retry)

    async def generate(self, req: ImageGenRequest) -> ImageGenResult:
        if not self.api_key:
            raise RuntimeError("xAI image backend requires image_api_key.")
        import aiohttp

        model = (req.model or self.model or "grok-imagine-image").strip()
        out_dir = Path(req.output_dir) if req.output_dir else self.output_dir
        ref_uris = await asyncio.to_thread(_read_ref_data_uris, req.reference_paths, REFERENCE_LIMITS["xai"])
        is_edit = bool(ref_uris) or req.mode == "edit"
        if is_edit and not ref_uris:
            raise ValueError("xAI /v1/images/edits requires at least one reference image.")

        url = f"{self.api_base}/images/edits" if is_edit else f"{self.api_base}/images/generations"
        payload: dict[str, Any] = {
            "model": model,
            "prompt": req.prompt,
            "n": max(1, min(10, int(req.options.get("n", 1) or 1))),
        }
        if is_edit:
            image_items = [{"type": "image_url", "url": u} for u in ref_uris]
            if len(image_items) == 1:
                payload["image"] = image_items[0]
            else:
                payload["images"] = image_items
        if (not is_edit or len(ref_uris) > 1) and req.aspect_ratio in _XAI_ASPECT_RATIOS:
            payload["aspect_ratio"] = req.aspect_ratio
        res_lc = (req.resolution or "").strip().lower()
        if res_lc in {"1k", "2k"}:
            payload["resolution"] = res_lc
        elif res_lc == "4k":
            payload["resolution"] = "2k"
        resp_fmt = str(req.options.get("response_format") or "").strip().lower()
        if resp_fmt in {"url", "b64_json"}:
            payload["response_format"] = resp_fmt
        quality = str(req.options.get("quality") or "").strip().lower()
        if quality in _XAI_QUALITIES:
            payload["quality"] = quality

        headers = {"Authorization": f"Bearer {self.api_key}", "Content-Type": "application/json"}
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
                            msg = _extract_error_msg(data)
                            if resp.status in _RETRYABLE_STATUSES and attempt < attempts - 1:
                                await asyncio.sleep(min(6.0, 0.8 * (2**attempt)))
                                continue
                            raise RuntimeError(f"xAI image API error ({resp.status}): {msg}")
                        break
                except (aiohttp.ClientError, TimeoutError):
                    if attempt < attempts - 1:
                        await asyncio.sleep(min(6.0, 0.8 * (2**attempt)))
                        continue
                    raise
            return await self._parse_response(session, data, model=model, output_dir=out_dir, proxy=proxy)

    async def _parse_response(
        self, session: Any, data: Any, *, model: str, output_dir: Path, proxy: str | None
    ) -> ImageGenResult:
        if not isinstance(data, dict) or not data.get("data"):
            err = data.get("error") if isinstance(data, dict) else data
            raise RuntimeError(f"xAI image API returned no images: {err}")
        output_paths: list[str] = []
        texts: list[str] = []
        for item in data["data"]:
            if not isinstance(item, dict):
                continue
            if item.get("b64_json"):
                raw = base64.b64decode(item["b64_json"])
                ext = _ext_from_mime(str(item.get("mime_type") or data.get("output_format") or "png"))
                output_paths.append(await asyncio.to_thread(_save_bytes, raw, output_dir, fallback_ext=ext))
            elif isinstance(item.get("url"), str) and item["url"]:
                output_paths.append(await _download_to_dir(session, item["url"], output_dir, proxy=proxy))
            if isinstance(item.get("revised_prompt"), str) and item["revised_prompt"].strip():
                texts.append(item["revised_prompt"].strip())
        if not output_paths:
            raise RuntimeError("xAI image API returned no usable image payloads.")
        return ImageGenResult(
            output_paths=output_paths,
            text_response="\n".join(texts),
            provider_id="builtin",
            model=model,
            metadata={"protocol": "xai"},
        )


class DashScopeImageBackend:
    """Alibaba Cloud DashScope sync multimodal-generation and async image-synthesis backend."""

    def __init__(
        self,
        *,
        api_base: str = "",
        api_key: str = "",
        model: str = "wan2.7-image-pro",
        timeout: float = DEFAULT_JOB_TIMEOUT,
        output_dir: str | Path = ".",
        proxy: str = "",
        poll_interval: float = 1.5,
        max_attempts: int = 3,
        smart_retry: bool = True,
    ) -> None:
        self.api_base = _normalize_dashscope_base(api_base)
        self.api_key = (api_key or "").strip()
        self.model = (model or "wan2.7-image-pro").strip()
        self.timeout = max(5.0, float(timeout))
        self.output_dir = Path(output_dir)
        self.proxy = (proxy or "").strip()
        self.poll_interval = max(0.01, float(poll_interval))
        self.max_attempts = max(1, min(10, int(max_attempts)))
        self.smart_retry = bool(smart_retry)

    @staticmethod
    def _use_async_mode(model: str, options: dict[str, Any]) -> bool:
        if "async_mode" in options:
            return bool(options["async_mode"])
        return (model or "").strip().lower().startswith(_DASHSCOPE_ASYNC_PREFIXES)

    async def generate(self, req: ImageGenRequest) -> ImageGenResult:
        if not self.api_key:
            raise RuntimeError("DashScope image backend requires image_api_key.")
        import aiohttp

        model = (req.model or self.model or "wan2.7-image-pro").strip()
        out_dir = Path(req.output_dir) if req.output_dir else self.output_dir
        ref_uris = await asyncio.to_thread(_read_ref_data_uris, req.reference_paths, REFERENCE_LIMITS["dashscope"])
        proxy = self.proxy or None
        deadline = time.monotonic() + self.timeout
        timeout_cfg = aiohttp.ClientTimeout(total=self.timeout)
        async with aiohttp.ClientSession(timeout=timeout_cfg) as session:
            if self._use_async_mode(model, req.options):
                return await self._generate_async(
                    session, req, model=model, ref_uris=ref_uris, output_dir=out_dir, proxy=proxy, deadline=deadline
                )
            return await self._generate_sync(
                session, req, model=model, ref_uris=ref_uris, output_dir=out_dir, proxy=proxy
            )

    async def _generate_sync(
        self,
        session: Any,
        req: ImageGenRequest,
        *,
        model: str,
        ref_uris: list[str],
        output_dir: Path,
        proxy: str | None,
    ) -> ImageGenResult:
        url = f"{self.api_base}{_DASHSCOPE_SYNC_PATH}"
        content: list[dict[str, Any]] = [{"text": req.prompt}]
        for uri in ref_uris:
            content.append({"image": uri})
        params: dict[str, Any] = {
            "size": _resolve_dashscope_size(req.aspect_ratio, req.resolution, model, has_ref=bool(ref_uris)),
            "n": max(1, min(4, int(req.options.get("n", 1) or 1))),
        }
        model_lc = model.lower()
        if not model_lc.startswith("z-image"):
            params["watermark"] = bool(req.options.get("watermark", False))
            neg = str(req.options.get("negative_prompt") or "").strip()
            if neg and not model_lc.startswith("wan2.7"):
                params["negative_prompt"] = neg
            if not model_lc.startswith("wan2.7"):
                params["prompt_extend"] = bool(req.options.get("prompt_extend", False))

        payload = {"model": model, "input": {"messages": [{"role": "user", "content": content}]}, "parameters": params}
        headers = {"Authorization": f"Bearer {self.api_key}", "Content-Type": "application/json"}
        attempts = self.max_attempts if self.smart_retry else 1
        data: Any = None
        for attempt in range(attempts):
            try:
                async with session.post(url, headers=headers, json=payload, proxy=proxy) as resp:
                    data = await safe_response_json(resp)
                    if resp.status >= 400 or (isinstance(data, dict) and data.get("code")):
                        msg = _extract_error_msg(data)
                        if resp.status in _RETRYABLE_STATUSES and attempt < attempts - 1:
                            await asyncio.sleep(min(6.0, 0.8 * (2**attempt)))
                            continue
                        raise RuntimeError(f"DashScope sync API error ({resp.status}): {msg}")
                    break
            except Exception as exc:
                if isinstance(exc, RuntimeError):
                    raise
                if attempt < attempts - 1:
                    await asyncio.sleep(min(6.0, 0.8 * (2**attempt)))
                    continue
                raise

        remote_urls: list[str] = []
        texts: list[str] = []
        choices = ((data.get("output") or {}).get("choices") or []) if isinstance(data, dict) else []
        for choice in choices:
            for item in ((choice.get("message") or {}).get("content") or []):
                if isinstance(item, dict):
                    if isinstance(item.get("image"), str) and item["image"]:
                        remote_urls.append(item["image"])
                    elif isinstance(item.get("text"), str) and item["text"].strip():
                        texts.append(item["text"].strip())
        if not remote_urls:
            raise RuntimeError("DashScope sync API returned no images.")
        paths = [await _download_to_dir(session, u, output_dir, proxy=proxy) for u in dict.fromkeys(remote_urls)]
        return ImageGenResult(
            output_paths=paths,
            text_response="\n".join(texts),
            provider_id="builtin",
            model=model,
            metadata={"protocol": "dashscope", "mode": "sync"},
        )

    async def _generate_async(
        self,
        session: Any,
        req: ImageGenRequest,
        *,
        model: str,
        ref_uris: list[str],
        output_dir: Path,
        proxy: str | None,
        deadline: float | None = None,
    ) -> ImageGenResult:
        import aiohttp

        is_edit = bool(ref_uris) or req.mode == "edit"
        if is_edit and not ref_uris:
            raise ValueError("DashScope image edit requires at least one reference image.")
        url = f"{self.api_base}{_DASHSCOPE_ASYNC_I2I_PATH if is_edit else _DASHSCOPE_ASYNC_T2I_PATH}"
        input_obj: dict[str, Any] = {"prompt": req.prompt}
        if is_edit and ref_uris:
            input_obj["images"] = ref_uris
            if req.options.get("function"):
                input_obj["function"] = str(req.options["function"])
        if req.options.get("negative_prompt"):
            input_obj["negative_prompt"] = str(req.options["negative_prompt"])
        params = {
            "size": _resolve_dashscope_size(req.aspect_ratio, req.resolution, model, has_ref=is_edit),
            "n": max(1, min(4, int(req.options.get("n", 1) or 1))),
        }
        headers = {
            "Authorization": f"Bearer {self.api_key}",
            "Content-Type": "application/json",
            "X-DashScope-Async": "enable",
        }
        attempts = self.max_attempts if self.smart_retry else 1
        sub: Any = None
        for attempt in range(attempts):
            try:
                async with session.post(
                    url, headers=headers, json={"model": model, "input": input_obj, "parameters": params}, proxy=proxy
                ) as resp:
                    sub = await safe_response_json(resp)
                    if resp.status >= 400 or (isinstance(sub, dict) and sub.get("code")):
                        msg = _extract_error_msg(sub)
                        if resp.status in _RETRYABLE_STATUSES and attempt < attempts - 1:
                            await asyncio.sleep(min(6.0, 0.8 * (2**attempt)))
                            continue
                        raise RuntimeError(f"DashScope async submit error ({resp.status}): {msg}")
                    break
            except Exception as exc:
                if isinstance(exc, RuntimeError):
                    raise
                if attempt < attempts - 1:
                    await asyncio.sleep(min(6.0, 0.8 * (2**attempt)))
                    continue
                raise

        task_id = str(((sub.get("output") or {}).get("task_id") or "") if isinstance(sub, dict) else "").strip()
        if not task_id:
            raise RuntimeError("DashScope async submit did not return task_id.")

        eff_deadline = deadline if deadline is not None else (time.monotonic() + self.timeout)
        poll_url = f"{self.api_base}/api/v1/tasks/{task_id}"
        poll_headers = {"Authorization": f"Bearer {self.api_key}"}
        last_status = "PENDING"
        while True:
            rem = eff_deadline - time.monotonic()
            if rem <= 0:
                raise TimeoutError(f"DashScope async task timed out ({task_id}, status={last_status}).")
            try:
                poll_timeout = aiohttp.ClientTimeout(total=max(1.0, rem))
                async with session.get(poll_url, headers=poll_headers, proxy=proxy, timeout=poll_timeout) as presp:
                    pdata = await safe_response_json(presp)
                    if presp.status >= 400:
                        if presp.status in _RETRYABLE_STATUSES and time.monotonic() < eff_deadline:
                            await asyncio.sleep(min(self.poll_interval, max(0.01, eff_deadline - time.monotonic())))
                            continue
                        raise RuntimeError(f"DashScope task poll error ({presp.status}): {_extract_error_msg(pdata)}")
            except RuntimeError:
                raise
            except Exception as exc:
                if time.monotonic() >= eff_deadline:
                    raise TimeoutError(f"DashScope async task timed out ({task_id}, last_err={type(exc).__name__}).") from exc
                await asyncio.sleep(min(self.poll_interval, max(0.01, eff_deadline - time.monotonic())))
                continue

            output = pdata.get("output") if isinstance(pdata, dict) else {}
            status = str((output or {}).get("task_status") or "").upper()
            if status:
                last_status = status
            if status == "SUCCEEDED":
                urls = [
                    str(r["url"])
                    for r in ((output or {}).get("results") or [])
                    if isinstance(r, dict) and r.get("url")
                ]
                if not urls:
                    raise RuntimeError("DashScope async task succeeded without result URLs.")
                paths = [await _download_to_dir(session, u, output_dir, proxy=proxy) for u in dict.fromkeys(urls)]
                return ImageGenResult(
                    output_paths=paths,
                    text_response="",
                    provider_id="builtin",
                    model=model,
                    metadata={"protocol": "dashscope", "mode": "async", "task_id": task_id},
                )
            if status in {"FAILED", "CANCELED", "UNKNOWN"}:
                msg = (output or {}).get("message") or (output or {}).get("code") or status
                raise RuntimeError(f"DashScope async task failed ({task_id}): {msg}")
            if time.monotonic() >= eff_deadline:
                raise TimeoutError(f"DashScope async task timed out ({task_id}, status={last_status}).")
            await asyncio.sleep(min(self.poll_interval, max(0.01, eff_deadline - time.monotonic())))


__all__ = ["DashScopeImageBackend", "XAIImageBackend", "normalize_image_provider", "safe_response_json"]
