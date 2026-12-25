"""AstrBot Dynamics v2 — Visual Media extension package."""

from .defaults import API_PREFIX, PLUGIN_ID, PLUGIN_VERSION
from .main import VisualMediaPlugin, VisualMediaRuntime
from .models import (
    CharacterProfile,
    ImageGenRequest,
    ImageGenResult,
    ImageJob,
    MediaPreference,
    SplitSticker,
    StickerEntry,
    StickerSearchResult,
)

__all__ = [
    "API_PREFIX",
    "PLUGIN_ID",
    "PLUGIN_VERSION",
    "CharacterProfile",
    "ImageGenRequest",
    "ImageGenResult",
    "ImageJob",
    "MediaPreference",
    "SplitSticker",
    "StickerEntry",
    "StickerSearchResult",
    "VisualMediaPlugin",
    "VisualMediaRuntime",
]
