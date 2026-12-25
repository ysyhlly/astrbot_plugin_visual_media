"""Bounded command attachments. An unreadable edit target must never trigger history lookup."""

from __future__ import annotations

import asyncio
import base64
import binascii
import io
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import unquote, urlsplit

from ..defaults import MAX_IMAGE_BYTES
from .url_guard import ImageTooLargeError, fetch_safe_image_bytes

TOO_LARGE = f"附带图片体积超过上限（{MAX_IMAGE_BYTES // (1024 * 1024)} MiB），请压缩后重新发送。"
UNREADABLE = f"附带或引用的图片无法读取，请重新附带不超过 {MAX_IMAGE_BYTES // (1024 * 1024)} MiB 的原图。"


@dataclass(frozen=True, slots=True)
class ImageInput:
    """A job label pins an implicit selection across the command's progress reply."""

    data: bytes | None = None
    error: str = ""
    job_label: str = ""


def _file_uri_to_path_str(raw_val: str) -> str:
    val = str(raw_val or "").strip()
    if not val.startswith("file://"):
        return val
    sp = urlsplit(val)
    path = unquote(sp.path or "")
    if sp.netloc and sp.netloc.lower() != "localhost":
        path = f"//{sp.netloc}{path}"
    if len(path) >= 3 and path[0] == "/" and path[1].isalpha() and path[2] == ":":
        path = path[1:]
    return path


def _read_local_input(value: str) -> ImageInput:
    try:
        if value.startswith("base64://"):
            encoded = value[9:]
            if len(encoded) > 4 * ((MAX_IMAGE_BYTES + 2) // 3):
                return ImageInput(error=TOO_LARGE)
            data = base64.b64decode(encoded, validate=True)
        else:
            raw = _file_uri_to_path_str(value)
            if raw.replace("\\", "/").startswith("//"):
                return ImageInput(error=UNREADABLE)
            file = Path(raw)
            if not file.is_file():
                return ImageInput(error=UNREADABLE)
            if file.stat().st_size > MAX_IMAGE_BYTES:
                return ImageInput(error=TOO_LARGE)
            with file.open("rb") as stream:
                data = stream.read(MAX_IMAGE_BYTES + 1)
    except (ValueError, OSError, binascii.Error):
        return ImageInput(error=UNREADABLE)
    if len(data) > MAX_IMAGE_BYTES:
        return ImageInput(error=TOO_LARGE)
    return ImageInput(data) if data else ImageInput(error=UNREADABLE)


def _read_local_image(raw_val: str) -> bytes | None:
    return _read_local_input(raw_val).data


def _field(segment: Any, name: str) -> Any:
    if isinstance(segment, dict):
        values = segment.get("data")
        if isinstance(values, dict) and name in values:
            return values[name]
        return segment.get(name)
    return getattr(segment, name, None)


def _kind(segment: Any) -> str:
    if isinstance(segment, dict):
        return str(segment.get("type") or "").lower()
    return type(segment).__name__.lower()


def _iter_image_segments(chain: Any, *, depth: int = 0) -> list[Any]:
    if depth > 3 or not isinstance(chain, (list, tuple)):
        return []
    # Prefer this message's own image. Never replace a failed target with a different segment.
    images = [seg for seg in chain if _kind(seg) == "image"]
    for seg in chain:
        if _kind(seg) == "reply":
            for attr in ("chain", "message"):
                images.extend(_iter_image_segments(_field(seg, attr), depth=depth + 1))
    return images


def _message_chain(event: Any) -> list[Any] | tuple[Any, ...]:
    chain = getattr(getattr(event, "message_obj", None), "message", None)
    if not chain and callable(getter := getattr(event, "get_messages", None)):
        chain = getter()
    return chain if isinstance(chain, (list, tuple)) else ()


def has_image_input(event: Any, *, unresolved_reply: bool = True) -> bool:
    try:
        chain = _message_chain(event)
        return bool(_iter_image_segments(chain) or "[图片]" in str(getattr(event, "message_str", ""))
                    or (unresolved_reply and any(_kind(seg) == "reply" for seg in chain)))
    except Exception:
        return True


async def read_image_input(event: Any) -> ImageInput:
    try:
        segments = _iter_image_segments(_message_chain(event))
        if not segments:
            return ImageInput(error=UNREADABLE) if has_image_input(event) else ImageInput()
        for attr in ("file", "path", "url"):
            val = str(_field(segments[0], attr) or "").strip()
            if not val:
                continue
            if val.startswith(("http://", "https://")):
                try:
                    data = await fetch_safe_image_bytes(val, max_bytes=MAX_IMAGE_BYTES, raise_on_oversize=True)
                except ImageTooLargeError:
                    return ImageInput(error=TOO_LARGE)
                except Exception:
                    continue
                if data:
                    return ImageInput(data) if len(data) <= MAX_IMAGE_BYTES else ImageInput(error=TOO_LARGE)
            else:
                local = await asyncio.to_thread(_read_local_input, val)
                if local.data or local.error == TOO_LARGE:
                    return local
    except Exception:
        return ImageInput(error=UNREADABLE)
    return ImageInput(error=UNREADABLE)


async def extract_first_image_bytes(event: Any) -> bytes | None:
    """Compatibility entry point used by /切图."""
    return (await read_image_input(event)).data


def verify_image(data: bytes) -> bool:
    from PIL import Image

    try:
        with Image.open(io.BytesIO(data)) as image:
            image.verify()
        return True
    except (OSError, ValueError, SyntaxError, Image.DecompressionBombError):
        return False


async def read_edit_input(event: Any, image_bytes: bytes | None = None) -> ImageInput:
    value = ImageInput(image_bytes) if image_bytes is not None else await read_image_input(event)
    if value.data is not None:
        if len(value.data) > MAX_IMAGE_BYTES:
            return ImageInput(error=TOO_LARGE)
        if not await asyncio.to_thread(verify_image, value.data):
            return ImageInput(error=UNREADABLE)
    return value
