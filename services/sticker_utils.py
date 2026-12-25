"""Pure text tokenization, perceptual hashing, and vector similarity helpers for stickers."""

from __future__ import annotations

import io
import math
import re
from typing import Any

from ..defaults import PHASH_SIZE
from ..models import StickerEntry

_CJK_RE = re.compile(r"[\u4e00-\u9fff\u3400-\u4dbf]")
_WORD_RE = re.compile(r"[a-z0-9_]+|[\u4e00-\u9fff\u3400-\u4dbf]+")


def normalize_labels(values: Any, *, max_items: int = 8) -> list[str]:
    if values is None:
        return []
    if isinstance(values, str):
        raw = [part.strip() for part in re.split(r"[,，;/|\n]+", values) if part.strip()]
    elif isinstance(values, (list, tuple, set)):
        raw = [str(item).strip() for item in values if str(item or "").strip()]
    else:
        return []
    seen: set[str] = set()
    out: list[str] = []
    for item in raw:
        key = item.casefold()
        if key not in seen:
            seen.add(key)
            out.append(item[:40])
            if len(out) >= max_items:
                break
    return out


def tokenize_text(text: str) -> list[str]:
    """Tokenize mixed Chinese/English text into words + CJK unigrams & bigrams."""
    tokens: list[str] = []
    for chunk in _WORD_RE.findall(str(text or "").casefold()):
        if _CJK_RE.match(chunk[0]):
            tokens.extend(list(chunk))
            if len(chunk) >= 2:
                tokens.extend(chunk[i : i + 2] for i in range(len(chunk) - 1))
        else:
            tokens.append(chunk)
    return tokens


def build_search_document(entry: StickerEntry, *, for_bm25: bool = False) -> str:
    """Build weighted search text favoring overlay_text, character, tags, and scenes."""
    parts: list[str] = []
    if entry.overlay_text:
        parts.extend([entry.overlay_text] * (3 if for_bm25 else 1))
    if entry.character:
        parts.extend([entry.character] * (2 if for_bm25 else 1))
    if entry.description:
        parts.append(entry.description)
    parts.extend(entry.tags * (2 if for_bm25 else 1))
    parts.extend(entry.scenes * (2 if for_bm25 else 1))
    parts.extend(entry.emotions)
    if entry.category:
        parts.append(entry.category)
    return " ".join(p.strip() for p in parts if p and p.strip())


def hamming_distance(hash1: str, hash2: str) -> int:
    if not hash1 or not hash2 or len(hash1) != len(hash2):
        return 999
    try:
        return (int(hash1, 16) ^ int(hash2, 16)).bit_count()
    except ValueError:
        return 999


def sniff_image_mime(data: bytes, fallback_ext: str = "png") -> str:
    """Detect real image MIME type from magic bytes, falling back to extension/format."""
    if data:
        if data[:8] == b"\x89PNG\r\n\x1a\n":
            return "image/png"
        if data[:3] == b"\xff\xd8\xff":
            return "image/jpeg"
        if data[:4] == b"GIF8":
            return "image/gif"
        if len(data) >= 12 and data[:4] == b"RIFF" and data[8:12] == b"WEBP":
            return "image/webp"
        if data[:2] == b"BM":
            return "image/bmp"
        if len(data) >= 12 and data[4:8] == b"ftyp":
            brand = data[8:12].lower()
            if b"avif" in brand or b"avis" in brand:
                return "image/avif"
            if b"heic" in brand or b"heix" in brand or b"mif1" in brand:
                return "image/heic"
    ext = str(fallback_ext or "").strip().lower().lstrip(".")
    if ext in {"jpg", "jpeg"}:
        return "image/jpeg"
    if ext in {"png", "gif", "webp", "bmp", "avif"}:
        return f"image/{ext}"
    return "image/png"


def inspect_image_bytes(data: bytes) -> tuple[int, int, str, str]:
    """Lazy-import Pillow to inspect (width, height, format, dHash)."""
    try:
        from PIL import Image
    except ImportError:
        mime = sniff_image_mime(data)
        return 0, 0, mime.split("/", 1)[-1], ""

    try:
        with Image.open(io.BytesIO(data)) as im:
            width, height = im.size
            fmt = (im.format or "PNG").lower()
            if fmt == "mpo":
                fmt = "jpg"
            if getattr(im, "is_animated", False):
                return width, height, fmt, ""
            gray = im.convert("L").resize((PHASH_SIZE + 1, PHASH_SIZE), Image.Resampling.BILINEAR)
            getter = getattr(gray, "get_flattened_data", gray.getdata)
            pixels = list(getter())
            hash_int = 0
            for row in range(PHASH_SIZE):
                base = row * (PHASH_SIZE + 1)
                for col in range(PHASH_SIZE):
                    hash_int = (hash_int << 1) | (1 if pixels[base + col] > pixels[base + col + 1] else 0)
            hex_len = (PHASH_SIZE * PHASH_SIZE + 3) // 4
            return width, height, fmt, format(hash_int, f"0{hex_len}x")
    except Exception as exc:
        raise ValueError(f"不支持或已损坏的图片文件：{type(exc).__name__}") from exc


def cosine_similarity(vec_a: list[float], vec_b: list[float]) -> float:
    if not vec_a or not vec_b or len(vec_a) != len(vec_b):
        return 0.0
    try:
        import numpy as np

        a = np.asarray(vec_a, dtype=np.float32)
        b = np.asarray(vec_b, dtype=np.float32)
        denom = float(np.linalg.norm(a) * np.linalg.norm(b))
        return float(np.dot(a, b) / denom) if denom > 1e-12 else 0.0
    except ImportError:
        dot = sum(x * y for x, y in zip(vec_a, vec_b, strict=True))
        na = math.sqrt(sum(x * x for x in vec_a))
        nb = math.sqrt(sum(y * y for y in vec_b))
        denom = na * nb
        return (dot / denom) if denom > 1e-12 else 0.0
