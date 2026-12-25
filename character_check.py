"""Compatibility of the extension's character check with the host's existing vision permissions."""

from __future__ import annotations

from typing import Any

from chat_dynamics.sdk import model_profiles

ASTRA_UNSUPPORTED = "Astra 的识图授权仅用于核心回复，视觉扩展不能用它核对角色。"
LOCAL_REQUIRED = "角色核对需要已登记且支持识图的本地模型。"


def unsupported_reason(provider_id: str) -> str:
    provider = str(provider_id or "").strip()
    # Host reply authorization is scoped to Core. Never synthesize it or use an alternate provider.
    model = provider.rsplit("/", 1)[-1].casefold()
    if model == "astra" or model.endswith("-astra"):
        return ASTRA_UNSUPPORTED
    if provider and not model_profiles.supports(provider, "vision"):
        return LOCAL_REQUIRED
    # A blank ID follows the host default. Only the host can verify that route at invocation.
    return ""


def capability(config: dict[str, Any]) -> dict[str, Any]:
    provider = str(config.get("character_check_provider") or "").strip()
    reason = unsupported_reason(provider)
    return {
        "enabled": bool(config.get("character_check_enabled")),
        "state": "unsupported" if reason else ("local" if provider else "host_default"),
        "message": reason or "核对仅在宿主允许本地识图时执行。留空时由宿主校验默认模型。",
    }


def validate_change(before: dict[str, Any], after: dict[str, Any]) -> None:
    """Let operators disable a legacy incompatible setup or save unrelated preferences."""
    if not after.get("character_check_enabled"):
        return
    if (before.get("character_check_enabled")
            and after.get("character_check_provider") == before.get("character_check_provider")):
        return
    if reason := unsupported_reason(after.get("character_check_provider", "")):
        raise ValueError(f"{reason} 请关闭角色核对或选择获准的本地视觉模型。")


def unchecked(reason: str, message: str) -> dict[str, Any]:
    return {"status": "unknown", "reason": reason, "issues": [], "checked_images": 0,
            "message": f"角色未核对。{message}"}
