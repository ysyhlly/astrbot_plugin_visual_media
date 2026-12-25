"""Domain dataclasses for visual_media v2."""

from __future__ import annotations

import time
from dataclasses import asdict, dataclass, field
from typing import Any


@dataclass(slots=True)
class StickerEntry:
    sticker_id: str
    sha256: str
    file_path: str
    category: str = "general"
    description: str = ""
    overlay_text: str = ""
    tags: list[str] = field(default_factory=list)
    scenes: list[str] = field(default_factory=list)
    emotions: list[str] = field(default_factory=list)
    character: str = ""
    scope_mode: str = "public"
    origin_scope: str = ""
    phash: str = ""
    width: int = 0
    height: int = 0
    img_format: str = ""
    byte_size: int = 0
    is_favorite: bool = False
    use_count: int = 0
    last_used_at: float = 0.0
    created_at: float = field(default_factory=time.time)
    updated_at: float = field(default_factory=time.time)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(slots=True)
class StickerSearchResult:
    sticker: StickerEntry
    score: float
    lexical_score: float = 0.0
    embedding_score: float = 0.0
    matched_terms: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            **self.sticker.to_dict(),
            "score": round(self.score, 4),
            "lexical_score": round(self.lexical_score, 4),
            "embedding_score": round(self.embedding_score, 4),
            "matched_terms": list(self.matched_terms),
        }


@dataclass(slots=True)
class SplitSticker:
    index: int
    box: tuple[int, int, int, int]
    width: int
    height: int
    file_path: str = ""
    image_bytes: bytes = b""
    sticker_id: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "index": self.index,
            "box": list(self.box),
            "width": self.width,
            "height": self.height,
            "file_path": self.file_path,
            "sticker_id": self.sticker_id,
        }


@dataclass(slots=True)
class CharacterProfile:
    key: str
    name: str
    appearance: str = ""
    style: str = ""
    references: list[str] = field(default_factory=list)
    isolate_references: bool = False
    updated_at: float = field(default_factory=time.time)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(slots=True)
class ImageGenRequest:
    prompt: str
    mode: str = "generate"
    reference_paths: list[str] = field(default_factory=list)
    character_key: str = ""
    aspect_ratio: str = "1:1"
    resolution: str = "1K"
    provider: str = ""
    model: str = ""
    output_dir: str = ""
    options: dict[str, Any] = field(default_factory=dict)


@dataclass(slots=True)
class ImageGenResult:
    output_paths: list[str] = field(default_factory=list)
    text_response: str = ""
    provider_id: str = "builtin"
    model: str = ""
    metadata: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(slots=True)
class ImageJob:
    job_id: str
    mode: str
    status: str
    prompt: str
    character_key: str = ""
    provider_id: str = "builtin"
    model: str = ""
    aspect_ratio: str = "1:1"
    resolution: str = "1K"
    reference_paths: list[str] = field(default_factory=list)
    output_paths: list[str] = field(default_factory=list)
    text_response: str = ""
    check_result: dict[str, Any] | None = None
    error: str = ""
    requester_scope: str = ""
    created_at: float = field(default_factory=time.time)
    updated_at: float = field(default_factory=time.time)
    requester_user: str = field(default="", repr=False)
    retry_snapshot: dict[str, Any] | None = field(default=None, repr=False)

    @property
    def retry_reason(self) -> str:
        if not self.retry_snapshot:
            return "旧任务缺少完整参数或请求人信息，请重新提交。"
        return str(self.retry_snapshot.get("unavailable") or "")

    @property
    def character_references(self) -> list[str]:
        # Inputs supplied for editing never become identity-check material.
        offset = (self.retry_snapshot or {}).get("character_start", len(self.reference_paths))
        return self.reference_paths[offset:]

    def to_dict(self) -> dict[str, Any]:
        data = asdict(self)
        data.pop("requester_user")
        data.pop("retry_snapshot")
        return {**data, "retryable": not self.retry_reason, "retry_reason": self.retry_reason}


@dataclass(slots=True)
class MediaPreference:
    scope_key: str
    persona_id: str = ""
    frequency: str = "auto"
    allow_stickers: bool = True
    allow_generation: bool = True
    auto_collect: bool = False
    cooldown_seconds: float = 120.0
    preferred_character: str = ""
    updated_at: float = field(default_factory=time.time)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)
