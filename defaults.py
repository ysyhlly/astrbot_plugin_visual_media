"""Engineering defaults, constants, and ConfigSchemaManager wiring for visual_media v2."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

PLUGIN_ID = "visual_media"
PLUGIN_VERSION = "2.7.0"
API_PREFIX = "/api/dynamics/visual"
OFFICIAL_TAB_ID = "visual"
OFFICIAL_TAB_ORDER = 40

VALID_FREQUENCIES = frozenset({"auto", "less", "more", "off"})
VALID_SCOPE_MODES = frozenset({"public", "group", "reference", "pending"})
VALID_SPLIT_MODES = frozenset({"auto", "grid", "contour"})
VALID_JOB_STATUSES = frozenset({"queued", "running", "completed", "failed"})

DEFAULT_CATEGORIES = (
    "happy",
    "sad",
    "angry",
    "shy",
    "shock",
    "troll",
    "comfort",
    "greeting",
    "general",
)

MAX_IMAGE_BYTES = 20 * 1024 * 1024
MAX_CHARACTER_REFS = 8
REFERENCE_LIMITS = {"google": 8, "openai": 4, "dashscope": 4, "xai": 5}
MAX_TAGS = 8
MAX_SCENES = 4
MAX_EMOTIONS = 4
MAX_DESC_CHARS = 240
MAX_OVERLAY_CHARS = 120
PHASH_SIZE = 16
PHASH_HAMMING_THRESHOLD = 20
DEFAULT_COOLDOWN_SECONDS = 120.0
DEFAULT_JOB_TIMEOUT = 90.0

GOOGLE_API_BASE = "https://generativelanguage.googleapis.com/v1beta"
OPENAI_API_BASE = "https://api.openai.com/v1"
XAI_API_BASE = "https://api.x.ai/v1"
DASHSCOPE_API_BASE = "https://dashscope.aliyuncs.com"

IMAGE_PROVIDER_OPTIONS = ("google", "openai", "xai", "dashscope", "mock")
PROVIDER_DEFAULT_MODELS: dict[str, str] = {
    "google": "gemini-2.5-flash-image-preview",
    "openai": "gpt-image-1",
    "xai": "grok-imagine-image",
    "dashscope": "wan2.7-image-pro",
    "mock": "mock-image",
}
BUILTIN_DEFAULT_MODELS: frozenset[str] = frozenset(PROVIDER_DEFAULT_MODELS.values())
SECRET_KEYS: frozenset[str] = frozenset({"image_api_key"})
DIFF_VERSION_KEY = "_diff_version"
DIFF_VERSION = 2
IMAGE_PROVIDER_LABELS: dict[str, str] = {
    "google": "Google Gemini / Imagen",
    "openai": "OpenAI Images 兼容",
    "xai": "xAI (Grok Imagine)",
    "dashscope": "阿里云百炼 (DashScope / 通义万相 / Qwen-Image)",
    "mock": "本地模拟（测试用）",
}
_IMAGE_PROVIDER_ALIASES: dict[str, str] = {
    "aliyun": "dashscope",
    "alibaba": "dashscope",
    "bailian": "dashscope",
    "qwen": "dashscope",
    "wanx": "dashscope",
    "grok": "xai",
}


def normalize_image_provider(raw: Any, *, default: str = "google") -> str:
    val = str(raw or "").strip().lower()
    if not val:
        return default
    return _IMAGE_PROVIDER_ALIASES.get(val, val)


def scope_candidates(raw_scope: str) -> set[str]:
    clean = str(raw_scope or "").strip()
    if not clean:
        return set()
    cands = {clean}
    parts = clean.split(":")
    if len(parts) == 3 and parts[1].lower() in {"groupmessage", "group"}:
        group = parts[-1].rsplit("_", 1)[-1]
        cands.update((group, f"group:{group}", f"{parts[0]}:{group}", f"{parts[0]}:GroupMessage:{group}"))
    elif len(parts) == 2 and parts[0] == "group":
        cands.add(parts[1])
    return cands


def scopes_match(scope_a: str, scope_b: str) -> bool:
    a, b = str(scope_a or "").strip(), str(scope_b or "").strip()
    if not a or not b:
        return False
    if a == b:
        return True
    pa, pb = a.split(":"), b.split(":")
    if len(pa) >= 3 and len(pb) >= 3:
        if pa[0] != pb[0] or pa[1].lower() not in {"groupmessage", "group"} or pb[1].lower() not in {"groupmessage", "group"}:
            return False
        return pa[2] == pb[2]
    return a in scope_candidates(b) or b in scope_candidates(a)


def sticker_scope_matches(origin: str, current: str) -> bool:
    """A group sticker never becomes a private sticker just because two numeric IDs match."""
    def group(scope: str) -> tuple[str, str]:
        parts = str(scope or "").strip().split(":")
        if len(parts) == 1:
            return "", parts[0]
        if len(parts) == 2 and parts[0].lower() == "group":
            return "", parts[1]
        if len(parts) == 3 and parts[1].lower() in {"group", "groupmessage"}:
            return parts[0], parts[2].split("_")[-1]
        return "", ""

    pa, a = group(origin)
    pb, b = group(current)
    return bool(a and a == b and (not pa or not pb or pa == pb))


SUPPORTED_ASPECT_RATIOS = frozenset(
    {"1:1", "3:2", "2:3", "4:3", "3:4", "16:9", "9:16", "4:5", "5:4"}
)

CHARACTER_CHECK_SYSTEM_PROMPT = (
    "You are a character appearance verifier. Compare the standard character reference images "
    "against the newly generated images. Check identity traits only: hair color/style, eye color, "
    "accessories, and signature outfit cues (unless the prompt explicitly changed outfit/style). "
    'Return strict JSON only: {"status":"pass|mismatch|unknown","issues":["..."],"reason":"..."}.'
)

_SCHEMA_CACHE: dict[str, Any] | None = None
_MANAGER_CACHE: Any = None


def get_config_manager() -> Any:
    global _MANAGER_CACHE
    if _MANAGER_CACHE is None:
        from chat_dynamics.sdk import ConfigSchemaManager

        _MANAGER_CACHE = ConfigSchemaManager.from_file(Path(__file__).resolve().parent / "config_schema.json")
    return _MANAGER_CACHE


def load_conf_schema() -> dict[str, Any]:
    global _SCHEMA_CACHE
    if _SCHEMA_CACHE is not None:
        return dict(_SCHEMA_CACHE)
    schema_path = Path(__file__).resolve().parent / "_conf_schema.json"
    if schema_path.is_file():
        try:
            loaded = json.loads(schema_path.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                _SCHEMA_CACHE = loaded
                return dict(loaded)
        except (OSError, json.JSONDecodeError):
            pass
    return {}


def default_model_for_provider(provider: str) -> str:
    norm = normalize_image_provider(provider, default="google")
    return PROVIDER_DEFAULT_MODELS.get(norm, PROVIDER_DEFAULT_MODELS["google"])


def _is_masked_or_empty_secret(val: Any) -> bool:
    if val is None:
        return True
    text = str(val).strip()
    if not text:
        return True
    return set(text) <= {"•", "*"}


def _is_truthy_clear(val: Any) -> bool:
    return val is True or str(val or "").strip().lower() in {"true", "1", "yes"}


def _read_override_raw(config_path: Path) -> dict[str, Any]:
    if not config_path.is_file():
        return {}
    try:
        loaded = json.loads(config_path.read_text(encoding="utf-8-sig"))
        if isinstance(loaded, dict):
            return loaded
    except (OSError, json.JSONDecodeError):
        pass
    return {}


def _normalize_with_cleared(mgr: Any, merged: dict[str, Any], cleared_secrets: set[str]) -> dict[str, Any]:
    payload = dict(merged)
    for skey in cleared_secrets:
        payload[skey] = ""
        payload[f"{skey}__clear"] = True
    try:
        out = mgr.normalize(payload, allow_empty_secrets=bool(cleared_secrets))
    except TypeError:
        out = mgr.normalize(payload)
    for skey in cleared_secrets:
        out[skey] = ""
    return out


def normalize_base_visual_config(base_config: dict[str, Any] | None = None) -> dict[str, Any]:
    mgr = get_config_manager()
    merged = {k: v for k, v in dict(base_config or {}).items() if k != DIFF_VERSION_KEY and not str(k).endswith("__clear")}
    explicit_model = bool(str(merged.get("image_model") or "").strip())
    if "image_provider" in merged:
        norm_prov = normalize_image_provider(merged["image_provider"])
        merged["image_provider"] = norm_prov
        if not explicit_model:
            merged["image_model"] = default_model_for_provider(norm_prov)
    return mgr.normalize(merged)


def _migrate_override_dict(
    raw: dict[str, Any],
    base_cfg: dict[str, Any],
    mgr: Any,
) -> tuple[dict[str, Any], bool]:
    defs = mgr.defaults()
    clean = {k: v for k, v in raw.items() if k != DIFF_VERSION_KEY and not str(k).endswith("__clear")}
    if raw.get(DIFF_VERSION_KEY) == DIFF_VERSION:
        return {k: v for k, v in clean.items() if k in defs}, False
    if not clean:
        return {}, False
    migrated: dict[str, Any] = {}
    for k, v in clean.items():
        if k not in defs:
            continue
        if k in SECRET_KEYS and _is_masked_or_empty_secret(v):
            continue
        if v != base_cfg.get(k):
            migrated[k] = v
    return migrated, True


def _write_override_dict(config_path: Path, overrides: dict[str, Any]) -> None:
    config_path.parent.mkdir(parents=True, exist_ok=True)
    payload = {DIFF_VERSION_KEY: DIFF_VERSION, **overrides}
    config_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")


def load_config_overrides(config_path: Path, base_config: dict[str, Any] | None = None) -> dict[str, Any]:
    mgr = get_config_manager()
    base_cfg = normalize_base_visual_config(base_config)
    raw_saved = _read_override_raw(config_path)
    saved, did_migrate = _migrate_override_dict(raw_saved, base_cfg, mgr)
    if did_migrate and config_path.is_file():
        try:
            _write_override_dict(config_path, saved)
        except OSError:
            pass

    merged = dict(base_cfg)
    base_prov = normalize_image_provider(base_cfg.get("image_provider", "google"))
    cleared_secrets: set[str] = set()
    for key, val in saved.items():
        if key in SECRET_KEYS:
            if _is_masked_or_empty_secret(val):
                if not str(val or "").strip():
                    cleared_secrets.add(key)
                    merged[key] = ""
                continue
        merged[key] = val
    if "image_provider" in saved:
        norm_prov = normalize_image_provider(merged["image_provider"])
        merged["image_provider"] = norm_prov
        if "image_model" not in saved and str(merged.get("image_model") or "") in (
            "",
            default_model_for_provider(base_prov),
        ):
            merged["image_model"] = default_model_for_provider(norm_prov)
    return _normalize_with_cleared(mgr, merged, cleared_secrets)


def mask_visual_config(cfg: dict[str, Any]) -> dict[str, Any]:
    mgr = get_config_manager()
    payload = mgr.to_api_payload(cfg)
    masked = dict(payload["config"])
    key = str(cfg.get("image_api_key") or "")
    masked["image_api_key_masked"] = f"{key[:4]}***{key[-2:]}" if len(key) >= 8 else ("***" if key else "")
    return masked


def build_visual_config_payload(cfg: dict[str, Any]) -> dict[str, Any]:
    from .character_check import capability

    mgr = get_config_manager()
    payload = mgr.to_api_payload(cfg)
    payload["character_check"] = capability(cfg)
    key = str(cfg.get("image_api_key") or "")
    payload["config"]["image_api_key_masked"] = (
        f"{key[:4]}***{key[-2:]}" if len(key) >= 8 else ("***" if key else "")
    )
    payload["schema"] = load_conf_schema()
    payload["options"] = {
        "categories": list(DEFAULT_CATEGORIES),
        "aspect_ratios": sorted(SUPPORTED_ASPECT_RATIOS),
        "resolutions": ["1K", "2K", "4K"],
        "frequencies": sorted(VALID_FREQUENCIES),
        "providers": list(IMAGE_PROVIDER_OPTIONS),
        "provider_labels": dict(IMAGE_PROVIDER_LABELS),
        "provider_default_models": dict(PROVIDER_DEFAULT_MODELS),
    }
    return payload


def apply_visual_config_patch(runtime: Any, patch: dict[str, Any], config_path: Path) -> dict[str, Any]:
    from .character_check import validate_change

    mgr = get_config_manager()
    defs = mgr.defaults()
    base_cfg = getattr(runtime, "_base_config", None)
    base_ref = dict(base_cfg) if isinstance(base_cfg, dict) else dict(defs)
    existing_overrides, _ = _migrate_override_dict(_read_override_raw(config_path), base_ref, mgr)

    if patch.get("reset"):
        raw_gid = str(patch.get("group_id") or "").strip() or None
        reset_cfg = mgr.reset_group(runtime.config, group_id=raw_gid)
        validate_change(runtime.config, reset_cfg)
        runtime.config = reset_cfg
        if not raw_gid:
            existing_overrides = {
                k: runtime.config[k] for k in defs if runtime.config.get(k) != base_ref.get(k)
            }
        else:
            grp_keys = {item["key"] for g in mgr.groups if g["id"] == raw_gid for item in g["items"]}
            for k in grp_keys:
                if runtime.config.get(k) == base_ref.get(k):
                    existing_overrides.pop(k, None)
                else:
                    existing_overrides[k] = runtime.config[k]
    else:
        clean_patch: dict[str, Any] = {}
        cleared_secrets: set[str] = set()
        for skey in mgr.secret_keys:
            if _is_truthy_clear(patch.get(f"{skey}__clear")):
                cleared_secrets.add(skey)
        for k, v in patch.items():
            if str(k).endswith("__clear") or k == DIFF_VERSION_KEY:
                continue
            if k in mgr.secret_keys:
                if k in cleared_secrets or _is_masked_or_empty_secret(v):
                    continue
            clean_patch[k] = v

        if "image_provider" in clean_patch and clean_patch["image_provider"]:
            new_prov = normalize_image_provider(clean_patch["image_provider"])
            clean_patch["image_provider"] = new_prov
            inc_model = str(clean_patch.get("image_model") or "").strip()
            cur_model = str(runtime.config.get("image_model") or "").strip()
            if not inc_model and (not cur_model or cur_model in BUILTIN_DEFAULT_MODELS):
                clean_patch["image_model"] = default_model_for_provider(new_prov)

        merged_cfg = mgr.merge_patch(runtime.config, clean_patch)
        validate_change(runtime.config, merged_cfg)
        for skey in cleared_secrets:
            merged_cfg[skey] = ""
        runtime.config = merged_cfg

        for k in clean_patch:
            if k in defs:
                if runtime.config[k] == base_ref.get(k):
                    existing_overrides.pop(k, None)
                else:
                    existing_overrides[k] = runtime.config[k]
        for skey in cleared_secrets:
            if str(base_ref.get(skey) or "") == "":
                existing_overrides.pop(skey, None)
            else:
                existing_overrides[skey] = ""

    if runtime.library is not None:
        runtime.library.default_frequency = str(runtime.config.get("default_sticker_frequency", "auto"))
        runtime.library.enable_embeddings = bool(runtime.config.get("enable_embedding_search", True))
        runtime.library.embedding_provider_id = str(runtime.config.get("embedding_provider_id", "")).strip()
    if runtime.generation is not None:
        runtime.generation.backend.provider = normalize_image_provider(
            runtime.config.get("image_provider", "google"), default="google"
        )
        runtime.generation.backend.api_base = str(runtime.config.get("image_api_base", "")).strip().rstrip("/")
        runtime.generation.backend.api_key = str(runtime.config.get("image_api_key", "")).strip()
        runtime.generation.backend.model = str(
            runtime.config.get("image_model") or default_model_for_provider(runtime.generation.backend.provider)
        ).strip()
        runtime.generation.backend.timeout = float(runtime.config.get("total_timeout", DEFAULT_JOB_TIMEOUT))
        runtime.generation.backend.proxy = str(runtime.config.get("proxy", "")).strip()
        runtime.generation.backend.max_attempts = max(1, int(runtime.config.get("max_attempts_per_key", 3) or 1))
        runtime.generation.backend.smart_retry = bool(runtime.config.get("enable_smart_retry", True))
        runtime.generation.checker.enabled = bool(runtime.config.get("character_check_enabled", False))
        runtime.generation.checker.provider_id = str(runtime.config.get("character_check_provider", "")).strip()
        runtime.generation.checker.max_images = int(runtime.config.get("character_check_max_images", 2))
        runtime.generation.checker.timeout = float(runtime.config.get("character_check_timeout", 60))
    if runtime.tools is not None:
        runtime.tools.auto_collect_default = bool(runtime.config.get("auto_collect_stickers", False))

    _write_override_dict(config_path, existing_overrides)
    return build_visual_config_payload(runtime.config)
