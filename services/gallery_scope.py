"""Validate explicit gallery targets without changing how automatic intake assigns provenance."""

from __future__ import annotations

import re
from typing import Any

from ..defaults import VALID_SCOPE_MODES, sticker_scope_matches
from ..models import StickerEntry

_INVALID_GROUP = "群聊限定需要有效的目标群，请选择群聊或填写群号。"


def group_origin(raw: Any) -> str:
    """Accept the same exact group keys as sticker selection, never a wildcard or private UMO."""
    if isinstance(raw, int) and not isinstance(raw, bool):
        raw = str(raw)
    value = raw.strip() if isinstance(raw, str) else ""
    if (
        not value or len(value) > 128 or value.casefold() in {"global", "public", "private", "group", "all"}
        or re.search(r"[\s*?,，;/\\\x00-\x1f]", value)
        or any(not part for part in value.split(":"))
        or not sticker_scope_matches(value, value)
    ):
        raise ValueError(_INVALID_GROUP)
    return value


def upload_scope(item: dict[str, Any], defaults: dict[str, Any] | None = None) -> dict[str, str]:
    """Per-item targets override the batch default. Explicitly blank targets must fail."""
    defaults = defaults or {}
    mode = str(item.get("scope_mode") or defaults.get("scope_mode") or "public").strip()
    if mode not in VALID_SCOPE_MODES:
        raise ValueError("无效的表情可见范围。")
    origin = item.get("origin_scope", defaults.get("origin_scope") if mode == "group" else "")
    return {
        "scope_mode": mode,
        "origin_scope": group_origin(origin) if mode == "group" else str(origin or "").strip(),
    }


def check_duplicate_group(entry: StickerEntry, target: str) -> None:
    """A match for some callers is not enough if one key also covers other instances."""
    if (
        entry.scope_mode != "group"
        or not sticker_scope_matches(entry.origin_scope, target)
        or (entry.origin_scope.count(":") == 2) != (target.count(":") == 2)
    ):
        raise ValueError("重复图片的可见范围与目标群不同，请在图库中核对原图。")


def edit_scope(entry: StickerEntry, changes: dict[str, Any], *, gallery: bool) -> tuple[str, str]:
    """An existing group or pending source may be retained, never inferred from public metadata."""
    if "scope_mode" not in changes and "origin_scope" not in changes:
        return entry.scope_mode, entry.origin_scope
    mode = str(changes.get("scope_mode", entry.scope_mode)).strip()
    if mode not in VALID_SCOPE_MODES:
        raise ValueError("无效的表情可见范围。")
    if mode == "group":
        # Legacy internal review can move unbound pending rows out of the pool.
        # They remain invisible to every group until explicitly assigned.
        if not gallery and entry.scope_mode == "pending" and "origin_scope" not in changes:
            return mode, entry.origin_scope
        previous = entry.origin_scope if entry.scope_mode in {"pending", "group"} else ""
        return mode, group_origin(changes.get("origin_scope", previous))
    if mode == "pending" or mode == entry.scope_mode:
        return mode, entry.origin_scope
    return mode, ""
